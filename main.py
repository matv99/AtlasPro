import sys
import os
import json
import base64
import pathlib
import threading
import functools
import urllib.request
import urllib.parse
import urllib.error
import ssl
import math
import time
import traceback
import subprocess
from datetime import datetime
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

from PySide6.QtCore import QSettings, QObject, Slot, QUrl, QTimer, Qt, QStandardPaths, QRectF
from PySide6.QtGui import (
    QGuiApplication,
    QImage,
    QPainter,
    QPen,
    QFont,
    QColor,
    QFontMetricsF,
    QBrush,
    QDesktopServices,
)
from PySide6.QtWidgets import QApplication, QMainWindow, QMessageBox, QFileDialog
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
from PySide6.QtWebChannel import QWebChannel

from planning_lookup import resolve_planning_lookup
from model_export import export_model_package
from ui.splash_screen import AtlasProSplashScreen


# -------------------------------------------------------------------
# Export tuning
# -------------------------------------------------------------------
TARGET_ASPECT = 1.8
EDGE_SAMPLES = 120
TARGET_TICKS = 10
EXPORT_DELAY_MS = 260

# Detailed export defaults (JS drives these, but keep sane fallbacks)
DETAILED_EXPORT_ZOOM = 19
DETAILED_MAX_EDGE_PX = 8192  # safety clamp

_PROXY_CACHE_LOCK = threading.Lock()
_POSTCODE_PROXY_CACHE: dict[str, tuple[float, dict]] = {}
_REVERSE_PROXY_CACHE: dict[str, tuple[float, dict]] = {}
_OS_RESOURCE_PROXY_CACHE: dict[str, tuple[float, dict]] = {}
_PROXY_CACHE_MAX_ITEMS = 4000
_OS_PROXY_SSL_CONTEXT = ssl._create_unverified_context()
_OS_RESOURCE_PROXY_CACHE_MAX_ITEMS = 3000
_OS_RESOURCE_PROXY_DEFAULT_TTL_SEC = 180.0

_OS_PROXY_RATE_LOCK = threading.Lock()
_OS_PROXY_NEXT_ALLOWED_TS = 0.0
_OS_PROXY_BACKOFF_UNTIL_TS = 0.0
_OS_PROXY_BASE_INTERVAL_SEC = max(0.02, float(os.getenv("ATLAS_OS_PROXY_BASE_INTERVAL_SEC", "0.065")))
_OS_PROXY_DYNAMIC_INTERVAL_SEC = _OS_PROXY_BASE_INTERVAL_SEC
_OS_PROXY_MAX_INTERVAL_SEC = max(
    _OS_PROXY_BASE_INTERVAL_SEC,
    float(os.getenv("ATLAS_OS_PROXY_MAX_INTERVAL_SEC", "1.80")),
)
_OS_PROXY_RECOVER_STEP_SEC = max(0.005, float(os.getenv("ATLAS_OS_PROXY_RECOVER_STEP_SEC", "0.012")))
_OS_PROXY_BACKOFF_INTERVAL_SEC = max(
    _OS_PROXY_BASE_INTERVAL_SEC,
    float(os.getenv("ATLAS_OS_PROXY_BACKOFF_INTERVAL_SEC", "0.40")),
)

_OS_PROXY_INFLIGHT_LOCK = threading.Lock()
_OS_PROXY_INFLIGHT: dict[str, threading.Event] = {}


def _quantize_coord(value: str, decimals: int = 4) -> str:
    try:
        return f"{float(value):.{max(0, int(decimals))}f}"
    except Exception:
        return ""


def _proxy_cache_get(cache: dict[str, tuple[float, dict]], key: str, ttl_sec: float) -> dict | None:
    if not key:
        return None
    now = time.time()
    with _PROXY_CACHE_LOCK:
        row = cache.get(key)
        if not row:
            return None
        ts, payload = row
        if (now - float(ts)) > float(ttl_sec):
            cache.pop(key, None)
            return None
        return payload


def _proxy_cache_put(cache: dict[str, tuple[float, dict]], key: str, payload: dict, max_items: int = _PROXY_CACHE_MAX_ITEMS):
    if not key:
        return
    now = time.time()
    with _PROXY_CACHE_LOCK:
        cache[key] = (now, payload)
        if len(cache) <= max_items:
            return
        # Remove oldest entries first to keep memory bounded.
        overflow = len(cache) - max_items
        oldest = sorted(cache.items(), key=lambda kv: kv[1][0])[:overflow]
        for k, _ in oldest:
            cache.pop(k, None)


def _cache_max_age_sec(cache_control: str, fallback_sec: float = _OS_RESOURCE_PROXY_DEFAULT_TTL_SEC) -> float:
    text = str(cache_control or "")
    if not text:
        return float(fallback_sec)
    parts = [p.strip().lower() for p in text.split(",") if p.strip()]
    for part in parts:
        if not part.startswith("max-age="):
            continue
        try:
            value = float(part.split("=", 1)[1])
            # Keep a bounded local cache window to avoid stale map artifacts.
            return max(8.0, min(900.0, value))
        except Exception:
            continue
    return float(fallback_sec)


def _os_proxy_wait_for_slot():
    global _OS_PROXY_NEXT_ALLOWED_TS
    while True:
        with _OS_PROXY_RATE_LOCK:
            now = time.time()
            interval = _OS_PROXY_DYNAMIC_INTERVAL_SEC
            if now < _OS_PROXY_BACKOFF_UNTIL_TS:
                interval = max(interval, _OS_PROXY_BACKOFF_INTERVAL_SEC)
            wait_sec = _OS_PROXY_NEXT_ALLOWED_TS - now
            if wait_sec <= 0.0:
                _OS_PROXY_NEXT_ALLOWED_TS = now + interval
                return
        time.sleep(min(0.2, max(0.01, wait_sec)))


def _os_proxy_note_429(retry_after_sec: float):
    global _OS_PROXY_BACKOFF_UNTIL_TS, _OS_PROXY_NEXT_ALLOWED_TS, _OS_PROXY_DYNAMIC_INTERVAL_SEC
    cooldown = max(6.0, min(120.0, float(retry_after_sec or 15.0)))
    with _OS_PROXY_RATE_LOCK:
        now = time.time()
        _OS_PROXY_DYNAMIC_INTERVAL_SEC = min(
            _OS_PROXY_MAX_INTERVAL_SEC,
            max(_OS_PROXY_BASE_INTERVAL_SEC, (_OS_PROXY_DYNAMIC_INTERVAL_SEC * 1.6) + 0.05),
        )
        _OS_PROXY_BACKOFF_UNTIL_TS = max(_OS_PROXY_BACKOFF_UNTIL_TS, now + cooldown)
        _OS_PROXY_NEXT_ALLOWED_TS = max(
            _OS_PROXY_NEXT_ALLOWED_TS,
            now + max(_OS_PROXY_DYNAMIC_INTERVAL_SEC, min(3.0, cooldown * 0.45)),
        )


def _os_proxy_note_success():
    global _OS_PROXY_DYNAMIC_INTERVAL_SEC
    with _OS_PROXY_RATE_LOCK:
        if _OS_PROXY_DYNAMIC_INTERVAL_SEC <= _OS_PROXY_BASE_INTERVAL_SEC:
            return
        _OS_PROXY_DYNAMIC_INTERVAL_SEC = max(
            _OS_PROXY_BASE_INTERVAL_SEC,
            _OS_PROXY_DYNAMIC_INTERVAL_SEC - _OS_PROXY_RECOVER_STEP_SEC,
        )


def _parse_retry_after_seconds(header_val: str) -> float:
    text = str(header_val or "").strip()
    if not text:
        return 0.0
    try:
        return max(0.0, float(text))
    except Exception:
        return 0.0


def _os_resource_cache_get(key: str) -> dict | None:
    if not key:
        return None
    now = time.time()
    with _PROXY_CACHE_LOCK:
        row = _OS_RESOURCE_PROXY_CACHE.get(key)
        if not row:
            return None
        ts, payload = row
        ttl_sec = float(payload.get("ttl_sec") or _OS_RESOURCE_PROXY_DEFAULT_TTL_SEC)
        if (now - float(ts)) > ttl_sec:
            _OS_RESOURCE_PROXY_CACHE.pop(key, None)
            return None
        return payload


def _os_resource_cache_put(key: str, payload: dict):
    if not key:
        return
    _proxy_cache_put(
        _OS_RESOURCE_PROXY_CACHE,
        key,
        payload,
        max_items=_OS_RESOURCE_PROXY_CACHE_MAX_ITEMS,
    )


def _os_resource_cache_get_stale(key: str) -> dict | None:
    if not key:
        return None
    with _PROXY_CACHE_LOCK:
        row = _OS_RESOURCE_PROXY_CACHE.get(key)
        if not row:
            return None
        return row[1]


def _os_proxy_inflight_enter(key: str) -> tuple[bool, threading.Event]:
    with _OS_PROXY_INFLIGHT_LOCK:
        event = _OS_PROXY_INFLIGHT.get(key)
        if event is not None:
            return False, event
        event = threading.Event()
        _OS_PROXY_INFLIGHT[key] = event
        return True, event


def _os_proxy_inflight_done(key: str):
    with _OS_PROXY_INFLIGHT_LOCK:
        event = _OS_PROXY_INFLIGHT.pop(key, None)
    if event is not None:
        event.set()


def _cache_key_to_lat_lon(key: str) -> tuple[float, float] | None:
    parts = str(key or "").split(",")
    if len(parts) < 2:
        return None
    try:
        return float(parts[0]), float(parts[1])
    except Exception:
        return None


def _distance_m_ll(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    rad = math.pi / 180.0
    mean_lat = ((lat1 + lat2) * 0.5) * rad
    dx = (lon2 - lon1) * (111320.0 * math.cos(mean_lat))
    dy = (lat2 - lat1) * 110540.0
    return math.hypot(dx, dy)


def _proxy_cache_get_nearby(
    cache: dict[str, tuple[float, dict]],
    *,
    lat: float,
    lon: float,
    ttl_sec: float,
    radius_m: float,
    require_postcode: bool = False,
    require_address: bool = False,
) -> dict | None:
    now = time.time()
    best_payload = None
    best_dist = float("inf")
    expired_keys: list[str] = []

    with _PROXY_CACHE_LOCK:
        for key, row in cache.items():
            ts, payload = row
            if (now - float(ts)) > float(ttl_sec):
                expired_keys.append(key)
                continue
            ll = _cache_key_to_lat_lon(key)
            if ll is None:
                continue
            row_lat, row_lon = ll
            d = _distance_m_ll(lat, lon, row_lat, row_lon)
            if d > radius_m or d >= best_dist:
                continue

            if require_postcode:
                postcode = ""
                if isinstance(payload, dict):
                    address = payload.get("address")
                    if isinstance(address, dict):
                        postcode = str(address.get("postcode") or "")
                    if not postcode:
                        postcode = str(payload.get("postcode") or "")
                if not postcode.strip():
                    continue

            if require_address:
                has_addr = False
                if isinstance(payload, dict):
                    if str(payload.get("display_name") or "").strip():
                        has_addr = True
                    elif isinstance(payload.get("address"), dict) and payload.get("address"):
                        has_addr = True
                    elif str(payload.get("postcode") or "").strip():
                        has_addr = True
                if not has_addr:
                    continue

            best_payload = payload
            best_dist = d

        for key in expired_keys:
            cache.pop(key, None)

    return best_payload


class WebPage(QWebEnginePage):
    def javaScriptConsoleMessage(self, level, message, line_number, source_id):
        lvl = {0: "INFO", 1: "WARN", 2: "ERROR"}.get(level, str(level))
        print(f"[JS {lvl}] {message} ({source_id}:{line_number})")


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if self.path.startswith("/os-resource-proxy"):
            def _send_os_proxy_response(
                *,
                status: int,
                body: bytes,
                content_type: str = "",
                content_encoding: str = "",
                cache_control: str = "",
                etag: str = "",
                last_modified: str = "",
            ) -> None:
                try:
                    self.send_response(int(status or 200))
                    self.send_header("Content-Type", content_type or "application/octet-stream")
                    if content_encoding:
                        self.send_header("Content-Encoding", content_encoding)
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Vary", "Origin")
                    if cache_control:
                        self.send_header("Cache-Control", cache_control)
                    else:
                        self.send_header("Cache-Control", "max-age=300")
                    if etag:
                        self.send_header("ETag", etag)
                    if last_modified:
                        self.send_header("Last-Modified", last_modified)
                    self.end_headers()
                    self.wfile.write(body or b"")
                except (BrokenPipeError, ConnectionResetError):
                    # Client may cancel tile requests while panning/zooming; this is expected.
                    return

            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            src = (qs.get("url", [""])[0] or "").strip()
            if not src:
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(b'{"error":"missing url"}')
                return

            src_url = urllib.parse.urlparse(src)
            if src_url.scheme not in {"http", "https"}:
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(b'{"error":"invalid scheme"}')
                return
            if src_url.netloc.lower() != "api.os.uk":
                self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(b'{"error":"host not allowed"}')
                return
            if not src_url.path.startswith("/maps/"):
                self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(b'{"error":"path not allowed"}')
                return

            # Defensive URL normalization: font paths can include spaces
            # (e.g. "Source Sans Pro Regular"), which must be percent-encoded.
            safe_src = urllib.parse.urlunparse(
                (
                    src_url.scheme,
                    src_url.netloc,
                    urllib.parse.quote(src_url.path, safe="/%:@!$&'()*+,;=-._~"),
                    urllib.parse.quote(src_url.params or "", safe="%:@!$&'()*+,;=-._~"),
                    urllib.parse.quote(src_url.query or "", safe="=&%:@!$'()*+,;/?-._~"),
                    urllib.parse.quote(src_url.fragment or "", safe="%:@!$&'()*+,;=-._~"),
                )
            )

            cached = _os_resource_cache_get(safe_src)
            if cached is not None:
                _send_os_proxy_response(
                    status=int(cached.get("status", 200) or 200),
                    body=bytes(cached.get("body", b"") or b""),
                    content_type=str(cached.get("content_type", "")),
                    content_encoding=str(cached.get("content_encoding", "")),
                    cache_control=str(cached.get("cache_control", "")),
                    etag=str(cached.get("etag", "")),
                    last_modified=str(cached.get("last_modified", "")),
                )
                return

            leader, inflight_event = _os_proxy_inflight_enter(safe_src)
            if not leader:
                inflight_event.wait(timeout=12.0)
                cached_after_wait = _os_resource_cache_get(safe_src)
                if cached_after_wait is not None:
                    _send_os_proxy_response(
                        status=int(cached_after_wait.get("status", 200) or 200),
                        body=bytes(cached_after_wait.get("body", b"") or b""),
                        content_type=str(cached_after_wait.get("content_type", "")),
                        content_encoding=str(cached_after_wait.get("content_encoding", "")),
                        cache_control=str(cached_after_wait.get("cache_control", "")),
                        etag=str(cached_after_wait.get("etag", "")),
                        last_modified=str(cached_after_wait.get("last_modified", "")),
                    )
                    return
                cached_stale = _os_resource_cache_get_stale(safe_src)
                if cached_stale is not None:
                    _send_os_proxy_response(
                        status=int(cached_stale.get("status", 200) or 200),
                        body=bytes(cached_stale.get("body", b"") or b""),
                        content_type=str(cached_stale.get("content_type", "")),
                        content_encoding=str(cached_stale.get("content_encoding", "")),
                        cache_control=str(cached_stale.get("cache_control", "")),
                        etag=str(cached_stale.get("etag", "")),
                        last_modified=str(cached_stale.get("last_modified", "")),
                    )
                    return

            req = urllib.request.Request(safe_src, headers={"User-Agent": "AtlasPro/1.0", "Accept": "*/*"})
            try:
                _os_proxy_wait_for_slot()
                with urllib.request.urlopen(req, timeout=20, context=_OS_PROXY_SSL_CONTEXT) as resp:
                    body = resp.read()
                    status = int(getattr(resp, "status", 200) or 200)
                    content_type = resp.headers.get("Content-Type", "application/octet-stream")
                    content_encoding = resp.headers.get("Content-Encoding", "")
                    cache_control = resp.headers.get("Cache-Control", "")
                    etag = resp.headers.get("ETag", "")
                    last_modified = resp.headers.get("Last-Modified", "")
                if status < 400:
                    _os_proxy_note_success()
                ttl_sec = _cache_max_age_sec(cache_control)
                _os_resource_cache_put(
                    safe_src,
                    {
                        "status": status,
                        "body": body,
                        "content_type": content_type,
                        "content_encoding": content_encoding,
                        "cache_control": cache_control,
                        "etag": etag,
                        "last_modified": last_modified,
                        "ttl_sec": ttl_sec,
                    },
                )
                _send_os_proxy_response(
                    status=status,
                    body=body,
                    content_type=content_type,
                    content_encoding=content_encoding,
                    cache_control=cache_control,
                    etag=etag,
                    last_modified=last_modified,
                )
                return
            except urllib.error.HTTPError as e:
                status = int(getattr(e, "code", 502) or 502)
                body = b""
                try:
                    body = e.read() or b""
                except Exception:
                    body = b""
                content_type = ""
                content_encoding = ""
                cache_control = ""
                etag = ""
                last_modified = ""
                try:
                    content_type = e.headers.get("Content-Type", "")
                    content_encoding = e.headers.get("Content-Encoding", "")
                    cache_control = e.headers.get("Cache-Control", "")
                    etag = e.headers.get("ETag", "")
                    last_modified = e.headers.get("Last-Modified", "")
                    if status == 429:
                        _os_proxy_note_429(_parse_retry_after_seconds(e.headers.get("Retry-After", "")))
                except Exception:
                    pass
                if not body:
                    body = json.dumps({"error": "os_upstream_http_error", "status": status}).encode("utf-8")
                    if not content_type:
                        content_type = "application/json"
                if status == 429:
                    cached_stale = _os_resource_cache_get_stale(safe_src)
                    if cached_stale is not None and int(cached_stale.get("status", 0) or 0) == 200:
                        _send_os_proxy_response(
                            status=200,
                            body=bytes(cached_stale.get("body", b"") or b""),
                            content_type=str(cached_stale.get("content_type", "")),
                            content_encoding=str(cached_stale.get("content_encoding", "")),
                            cache_control="max-age=20",
                            etag=str(cached_stale.get("etag", "")),
                            last_modified=str(cached_stale.get("last_modified", "")),
                        )
                        return
                    # Keep a short stale response to suppress immediate retry storms.
                    _os_resource_cache_put(
                        safe_src,
                        {
                            "status": status,
                            "body": body,
                            "content_type": content_type or "application/json",
                            "content_encoding": content_encoding,
                            "cache_control": "max-age=8",
                            "etag": etag,
                            "last_modified": last_modified,
                            "ttl_sec": 8.0,
                        },
                    )
                _send_os_proxy_response(
                    status=status,
                    body=body,
                    content_type=content_type,
                    content_encoding=content_encoding,
                    cache_control=cache_control,
                    etag=etag,
                    last_modified=last_modified,
                )
                return
            except Exception as e:
                _send_os_proxy_response(
                    status=502,
                    body=json.dumps({"error": "os_proxy_failed", "detail": str(e)}).encode("utf-8"),
                    content_type="application/json",
                )
                return
            finally:
                _os_proxy_inflight_done(safe_src)
        if self.path.startswith("/postcode-proxy"):
            from urllib.parse import urlparse, parse_qs
            try:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                lat = qs.get("lat", [""])[0]
                lon = qs.get("lon", [""])[0]
                if not lat or not lon:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(b'{"error":"missing lat/lon"}')
                    return
                try:
                    lat_f = float(lat)
                    lon_f = float(lon)
                except Exception:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(b'{"error":"invalid lat/lon"}')
                    return
                qlon = _quantize_coord(lon, 4)
                qlat = _quantize_coord(lat, 4)
                cache_key = f"{qlat},{qlon}"
                cached = _proxy_cache_get(_POSTCODE_PROXY_CACHE, cache_key, ttl_sec=10 * 60.0)
                if cached is not None:
                    data = json.dumps(cached).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Cache-Control", "max-age=300")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                nearby_cached = _proxy_cache_get_nearby(
                    _POSTCODE_PROXY_CACHE,
                    lat=lat_f,
                    lon=lon_f,
                    ttl_sec=10 * 60.0,
                    radius_m=95.0,
                    require_postcode=True,
                )
                if nearby_cached is not None:
                    data = json.dumps(nearby_cached).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Cache-Control", "max-age=240")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                postcode = ""
                # UK-only: postcodes.io reverse lookup (expand radius for rural coverage)
                try:
                    url = f"https://api.postcodes.io/postcodes?lon={lon}&lat={lat}&radius=1000&limit=1"
                    req = urllib.request.Request(url, headers={"User-Agent": "AtlasPro/1.0"})
                    with urllib.request.urlopen(req, timeout=6) as resp:
                        raw = resp.read()
                    payload = json.loads(raw.decode("utf-8"))
                    result = payload.get("result")
                    if isinstance(result, list) and result:
                        postcode = result[0].get("postcode") or ""
                except Exception:
                    postcode = ""
                if not postcode:
                    try:
                        url = f"http://api.postcodes.io/postcodes?lon={lon}&lat={lat}&radius=1000&limit=1"
                        req = urllib.request.Request(url, headers={"User-Agent": "AtlasPro/1.0"})
                        with urllib.request.urlopen(req, timeout=6) as resp:
                            raw = resp.read()
                        payload = json.loads(raw.decode("utf-8"))
                        result = payload.get("result")
                        if isinstance(result, list) and result:
                            postcode = result[0].get("postcode") or ""
                    except Exception:
                        postcode = ""

                if not postcode:
                    try:
                        url = f"https://api.postcodes.io/postcodes?lon={lon}&lat={lat}&radius=5000&limit=1"
                        req = urllib.request.Request(url, headers={"User-Agent": "AtlasPro/1.0"})
                        with urllib.request.urlopen(req, timeout=6) as resp:
                            raw = resp.read()
                        payload = json.loads(raw.decode("utf-8"))
                        result = payload.get("result")
                        if isinstance(result, list) and result:
                            postcode = result[0].get("postcode") or ""
                    except Exception:
                        postcode = ""
                if not postcode:
                    try:
                        url = f"http://api.postcodes.io/postcodes?lon={lon}&lat={lat}&radius=5000&limit=1"
                        req = urllib.request.Request(url, headers={"User-Agent": "AtlasPro/1.0"})
                        with urllib.request.urlopen(req, timeout=6) as resp:
                            raw = resp.read()
                        payload = json.loads(raw.decode("utf-8"))
                        result = payload.get("result")
                        if isinstance(result, list) and result:
                            postcode = result[0].get("postcode") or ""
                    except Exception:
                        postcode = ""

                # Fallback to Nominatim if postcodes.io returns nothing
                if not postcode:
                    try:
                        url = (
                            "https://nominatim.openstreetmap.org/reverse"
                            f"?format=json&addressdetails=1&zoom=18&lat={lat}&lon={lon}"
                        )
                        req = urllib.request.Request(
                            url,
                            headers={"User-Agent": "AtlasPro/1.0"},
                        )
                        with urllib.request.urlopen(req, timeout=10) as resp:
                            raw = resp.read()
                        payload = json.loads(raw.decode("utf-8"))
                        postcode = payload.get("address", {}).get("postcode") or ""
                    except Exception:
                        postcode = ""
                if not postcode:
                    try:
                        url = (
                            "http://nominatim.openstreetmap.org/reverse"
                            f"?format=json&addressdetails=1&zoom=18&lat={lat}&lon={lon}"
                        )
                        req = urllib.request.Request(
                            url,
                            headers={"User-Agent": "AtlasPro/1.0"},
                        )
                        with urllib.request.urlopen(req, timeout=10) as resp:
                            raw = resp.read()
                        payload = json.loads(raw.decode("utf-8"))
                        postcode = payload.get("address", {}).get("postcode") or ""
                    except Exception:
                        postcode = ""

                payload = {"address": {"postcode": postcode}}
                if postcode:
                    _proxy_cache_put(_POSTCODE_PROXY_CACHE, cache_key, payload)
                data = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "max-age=60")
                self.end_headers()
                self.wfile.write(data)
                return
            except Exception as e:
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                msg = json.dumps({"error": "proxy_failed", "detail": str(e)}).encode("utf-8")
                self.wfile.write(msg)
                return
        if self.path.startswith("/reverse-proxy"):
            from urllib.parse import urlparse, parse_qs

            try:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                lat = qs.get("lat", [""])[0]
                lon = qs.get("lon", [""])[0]
                zoom = qs.get("zoom", ["18"])[0]
                if not lat or not lon:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(b'{"error":"missing lat/lon"}')
                    return
                try:
                    lat_f = float(lat)
                    lon_f = float(lon)
                except Exception:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(b'{"error":"invalid lat/lon"}')
                    return

                qlon = _quantize_coord(lon, 4)
                qlat = _quantize_coord(lat, 4)
                qzoom = str(int(float(zoom))) if str(zoom).strip() else "18"
                cache_key = f"{qlat},{qlon},z{qzoom}"
                cached = _proxy_cache_get(_REVERSE_PROXY_CACHE, cache_key, ttl_sec=20 * 60.0)
                if cached is not None:
                    data = json.dumps(cached).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Cache-Control", "max-age=300")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                nearby_cached = _proxy_cache_get_nearby(
                    _REVERSE_PROXY_CACHE,
                    lat=lat_f,
                    lon=lon_f,
                    ttl_sec=20 * 60.0,
                    radius_m=32.0,
                    require_address=True,
                )
                if nearby_cached is not None:
                    data = json.dumps(nearby_cached).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Cache-Control", "max-age=240")
                    self.end_headers()
                    self.wfile.write(data)
                    return

                payload = {"display_name": "", "address": {}, "postcode": ""}

                def _fetch_reverse_payload(url: str) -> dict:
                    req = urllib.request.Request(
                        url,
                        headers={
                            "User-Agent": "AtlasPro/1.0",
                            "Accept": "application/json",
                        },
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=8) as resp:
                            raw = resp.read()
                    except ssl.SSLCertVerificationError:
                        with urllib.request.urlopen(req, timeout=8, context=_OS_PROXY_SSL_CONTEXT) as resp:
                            raw = resp.read()
                    except urllib.error.URLError as e:
                        if isinstance(getattr(e, "reason", None), ssl.SSLError):
                            with urllib.request.urlopen(req, timeout=8, context=_OS_PROXY_SSL_CONTEXT) as resp:
                                raw = resp.read()
                        else:
                            raise
                    data = json.loads(raw.decode("utf-8"))
                    address = data.get("address") if isinstance(data.get("address"), dict) else {}
                    return {
                        "display_name": data.get("display_name") or "",
                        "address": address,
                        "postcode": address.get("postcode") or data.get("postcode") or "",
                    }

                reverse_urls = [
                    (
                        "https://nominatim.openstreetmap.org/reverse"
                        f"?format=jsonv2&addressdetails=1&zoom={qzoom}&lat={lat}&lon={lon}"
                    ),
                    (
                        "https://nominatim.openstreetmap.org/reverse"
                        f"?format=json&addressdetails=1&zoom={qzoom}&lat={lat}&lon={lon}"
                    ),
                    (
                        "http://nominatim.openstreetmap.org/reverse"
                        f"?format=jsonv2&addressdetails=1&zoom={qzoom}&lat={lat}&lon={lon}"
                    ),
                ]
                for reverse_url in reverse_urls:
                    try:
                        candidate = _fetch_reverse_payload(reverse_url)
                    except Exception:
                        continue
                    has_candidate = bool(
                        str(candidate.get("display_name") or "").strip()
                        or (isinstance(candidate.get("address"), dict) and candidate.get("address"))
                        or str(candidate.get("postcode") or "").strip()
                    )
                    if has_candidate:
                        payload = candidate
                        break

                has_payload = bool(
                    str(payload.get("display_name") or "").strip()
                    or (isinstance(payload.get("address"), dict) and payload.get("address"))
                    or str(payload.get("postcode") or "").strip()
                )
                if has_payload:
                    _proxy_cache_put(_REVERSE_PROXY_CACHE, cache_key, payload)
                data = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "max-age=120")
                self.end_headers()
                self.wfile.write(data)
                return
            except Exception as e:
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                msg = json.dumps({"error": "reverse_proxy_failed", "detail": str(e)}).encode("utf-8")
                self.wfile.write(msg)
                return
        if self.path.startswith("/planning-lookup"):
            from urllib.parse import parse_qs, urlparse

            def _send_json(payload: dict, status: int = 200):
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "max-age=60")
                self.end_headers()
                self.wfile.write(data)

            try:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                postcode = " ".join((qs.get("postcode", [""])[0] or "").strip().upper().split())
                if not postcode:
                    _send_json({"error": "missing postcode"}, status=400)
                    return

                payload = resolve_planning_lookup(postcode)
                _send_json(payload, status=200 if payload.get("ok") else 502)
                return
            except Exception as e:
                _send_json({"ok": False, "error": "planning_lookup_failed", "detail": str(e)}, status=502)
                return
        super().do_GET()



class Bridge(QObject):
    """
    JS -> Python bridge.

    Supports:
      - exportToFileEx(with_margin, dashed_grid, show_north, show_scale)
      - exportToClipboardEx(with_margin, dashed_grid, show_north, show_scale)

      - exportAreaToFileEx(detailed, with_margin, dashed_grid, show_north, show_scale)
      - exportAreaToClipboardEx(detailed, with_margin, dashed_grid, show_north, show_scale)

    Detailed-stitch pipeline:
      - beginDetailedExport(meta_json, toClipboard, with_margin, dashed_grid, show_north, show_scale)
      - pushDetailedChunk(b64_png, x, y)
      - finishDetailedExport()

    Detailed-tiles pipeline:
      - exportDetailedTiles(meta_json, toClipboard, with_margin, dashed_grid, show_north, show_scale)
    """

    def __init__(self, window: "OSVectorMapWindow"):
        super().__init__()

        self._settings = QSettings("Atlas Pro", "Atlas Pro")
        self._last_export_dir = self._settings.value(
            "last_export_dir",
            QStandardPaths.writableLocation(QStandardPaths.PicturesLocation),
        )
        self._w = window

    @Slot()
    def jsReady(self):
        # Status bar hidden for clean UI; no-op.
        return

    @Slot()
    def mapReady(self):
        self._w._map_ready = True
        try:
            self._w._on_map_ready()
        except Exception:
            pass
        return
    @Slot(bool)
    def setDirty(self, dirty: bool):
        # JS notifies Python about unsaved changes; drives title '*' and prompts.
        try:
            self._w.set_project_dirty(bool(dirty))
        except Exception:
            pass

    # ---------------- Image export (current viewport) ----------------
    @Slot(bool, bool, bool, bool)
    def exportToFileEx(self, with_margin: bool, dashed_grid: bool, show_north: bool, show_scale: bool):
        self._w.export_image(
            to_clipboard=False,
            with_margin=with_margin,
            dashed_grid=dashed_grid,
            show_north=show_north,
            show_scale=show_scale,
        )

    @Slot(bool, bool, bool, bool)
    def exportToClipboardEx(self, with_margin: bool, dashed_grid: bool, show_north: bool, show_scale: bool):
        self._w.export_image(
            to_clipboard=True,
            with_margin=with_margin,
            dashed_grid=dashed_grid,
            show_north=show_north,
            show_scale=show_scale,
        )

    # ---------------- Project save/load ----------------
    @Slot()
    def saveProject(self):
        self._w.save_project()

    @Slot()
    def saveProjectAs(self):
        self._w.save_project_as()

    @Slot()
    def loadProject(self):
        self._w.load_project()

    @Slot()
    def initProject(self):
        self._w.init_project()

    @Slot(str)
    def loadProjectFromPath(self, path: str):
        self._w.load_project_from_path(path)


    @Slot()
    def requestClose(self):
        self._w.close()

    @Slot(str)
    def log(self, msg: str):
        print(f"[UI] {msg}")

    @Slot(str)
    def openExternalUrl(self, url: str):
        try:
            raw = (url or "").strip()
            if not raw:
                return
            target = QUrl(raw)
            scheme = target.scheme().lower() if target.isValid() else ""
            if scheme in {"http", "https", "file"}:
                QDesktopServices.openUrl(target)
                return
            local = pathlib.Path(raw)
            if local.exists():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(local)))
                return
        except Exception:
            return

    @Slot(str)
    def copyTextToClipboard(self, text: str):
        try:
            QGuiApplication.clipboard().setText(str(text or ""))
        except Exception:
            return

    @Slot(str)
    def setDefaultExportDir(self, path: str):
        self._w.set_default_export_dir(path)

    @Slot(result=str)
    def getDefaultExportDir(self) -> str:
        return self._w.get_default_export_dir()

    @Slot(result=str)
    def chooseDefaultExportDir(self) -> str:
        return self._w.choose_default_export_dir()

    @Slot(str)
    def export3DModel(self, meta_json: str):
        self._w.export_3d_model(meta_json)

    # ---------------- Area export mode ----------------
    @Slot()
    def enterAreaExportMode(self):
        self._w.enter_area_export_mode()

    @Slot()
    def cancelAreaExportMode(self):
        self._w.cancel_area_export_mode()

    @Slot(bool, bool, bool, bool, bool)
    def exportAreaToFileEx(self, detailed: bool, with_margin: bool, dashed_grid: bool, show_north: bool, show_scale: bool):
        self._w.export_area_png(
            to_clipboard=False,
            detailed=bool(detailed),
            with_margin=with_margin,
            dashed_grid=dashed_grid,
            show_north=show_north,
            show_scale=show_scale,
        )

    @Slot(bool, bool, bool, bool, bool)
    def exportAreaToClipboardEx(self, detailed: bool, with_margin: bool, dashed_grid: bool, show_north: bool, show_scale: bool):
        self._w.export_area_png(
            to_clipboard=True,
            detailed=bool(detailed),
            with_margin=with_margin,
            dashed_grid=dashed_grid,
            show_north=show_north,
            show_scale=show_scale,
        )

    @Slot(str, bool, bool, bool, bool, bool)
    def beginDetailedExport(self, meta_json: str, to_clipboard: bool, with_margin: bool, dashed_grid: bool, show_north: bool, show_scale: bool):
        self._w.begin_detailed_export(meta_json, bool(to_clipboard), bool(with_margin), bool(dashed_grid), bool(show_north), bool(show_scale))

    @Slot(str, bool, bool, bool, bool, bool)
    def exportDetailedTiles(self, meta_json: str, to_clipboard: bool, with_margin: bool, dashed_grid: bool, show_north: bool, show_scale: bool):
        self._w.export_detailed_tiles(meta_json, bool(to_clipboard), bool(with_margin), bool(dashed_grid), bool(show_north), bool(show_scale))

    @Slot(str, int, int)
    def pushDetailedChunk(self, b64_png: str, x: int, y: int):
        self._w.push_detailed_chunk(b64_png, int(x), int(y))

    @Slot()
    def finishDetailedExport(self):
        self._w.finish_detailed_export()


class OSVectorMapWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Atlas Pro")
        self.resize(1200, 800)
        self.setMinimumSize(1120, 640)

        self._base_dir = pathlib.Path(__file__).parent.resolve()
        self._map_ready = False

        self._detailed_session = None  # holds stitch state
        self._detailed_tiles_busy = False
        self._model_export_busy = False

        self._settings = QSettings("Atlas Pro", "Atlas Pro")

        # ---------------- Project state ----------------
        self._current_project_file = None  # full path to loaded/saved .lcs
        self._project_dirty = False

        self._autosave_timer = QTimer(self)
        self._autosave_timer.setInterval(2 * 60 * 1000)  # 2 minutes
        self._autosave_timer.timeout.connect(self._autosave_if_needed)
        self._autosave_timer.start()
        self._autosave_recovery_checked = False



        html_path = self._base_dir / "map.html"
        if not html_path.exists():
            QMessageBox.critical(self, "Error", f"Cannot find map.html at:\n{html_path}")
            raise SystemExit(1)

        self._httpd, self._http_thread, self._server_url = self._start_local_server(self._base_dir)

        self.view = QWebEngineView(self)
        page = WebPage(self.view)
        self.view.setPage(page)

        s = self.view.settings()
        s.setAttribute(QWebEngineSettings.JavascriptEnabled, True)
        s.setAttribute(QWebEngineSettings.LocalContentCanAccessRemoteUrls, True)
        s.setAttribute(QWebEngineSettings.LocalStorageEnabled, True)
        try:
            s.setAttribute(QWebEngineSettings.WebGLEnabled, True)
            s.setAttribute(QWebEngineSettings.Accelerated2dCanvasEnabled, True)
        except Exception:
            pass

        self._bridge = Bridge(self)
        self._channel = QWebChannel(self.view.page())
        self._channel.registerObject("bridge", self._bridge)
        self.view.page().setWebChannel(self._channel)

        self.setCentralWidget(self.view)

        # Hide the native Qt status bar for a clean, frameless-looking UI.
        sb = self.statusBar()
        try:
            sb.setSizeGripEnabled(False)
        except Exception:
            pass
        sb.hide()

        self.view.load(QUrl(f"{self._server_url}/map.html"))

    def run_js(self, js: str, cb=None):
        self.view.page().runJavaScript(js, cb if cb is not None else (lambda *_: None))

    def _on_map_ready(self):
        """Runs once after the JS side reports the map/export stack is ready."""
        if getattr(self, "_autosave_recovery_checked", False):
            return
        self._autosave_recovery_checked = True
        try:
            autosave_path = self._projects_dir() / "_autosave.lcs"
            if not autosave_path.exists():
                return
            # Only offer recovery if we're not already attached to a project file.
            if getattr(self, "_current_project_path", None):
                return
    
            try:
                data = autosave_path.read_text(encoding="utf-8")
            except Exception:
                return
    
            mb = QMessageBox(self)
            mb.setIcon(QMessageBox.Question)
            mb.setWindowTitle("Recover autosave?")
            mb.setText("An autosave project was found. Do you want to restore it?")
            mb.setInformativeText("This will load the last autosaved session (drawings and view).")
            mb.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
            mb.setDefaultButton(QMessageBox.Yes)
    
            if mb.exec() != QMessageBox.Yes:
                return
    
            # Load JSON into JS (tolerant loader handles legacy formats).
            js = "try{ ProjectAPI.loadProjectJSON(%s); }catch(e){ console.warn(e); }" % json.dumps(data)
            self.run_js(js)
    
            # Mark as dirty so user must explicitly save.
            self.set_project_dirty(True)
            self.toast("Autosave restored", level="info")
        except Exception:
            pass
    
    def toast(self, message: str, level: str = "info", duration_ms: int = 2200):
        """Show a non-blocking in-app toast (no-op if JS toast system is not ready)."""
        try:
            js = f"window.showToast && window.showToast({json.dumps(message)}, {json.dumps(level)}, {int(duration_ms)});"
            self.run_js(js)
        except Exception:
            pass

    def _report_detailed_progress(
        self,
        percent: int,
        stage: str,
        state: str = "running",
        auto_hide_ms: int = 0,
        kind: str = "detailed",
    ):
        """
        Push detailed-export progress to the web UI.
        state: running | awaiting_save | done | failed | cancelled
        """
        try:
            pct = max(0, min(100, int(percent)))
        except Exception:
            pct = 0
        payload = {
            "percent": pct,
            "stage": str(stage or ""),
            "state": str(state or "running"),
            "autoHideMs": max(0, int(auto_hide_ms or 0)),
            "kind": str(kind or "detailed"),
        }
        js = (
            "window.updateDetailedExportProgress && "
            f"window.updateDetailedExportProgress({json.dumps(payload)});"
        )
        QTimer.singleShot(0, lambda js=js: self.run_js(js))

    def _default_export_base_dir(self) -> pathlib.Path:
        docs = QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation)
        if not docs:
            docs = str(pathlib.Path.home() / "Documents")
        out_dir = pathlib.Path(docs) / "Atlas Pro"
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir

    def get_default_export_dir(self) -> str:
        configured = self._settings.value("default_export_dir", str(self._default_export_base_dir()))
        out_dir = pathlib.Path(str(configured)) if configured else self._default_export_base_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        return str(out_dir)

    def set_default_export_dir(self, path: str):
        if not path:
            return
        out_dir = pathlib.Path(path).expanduser()
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            self.toast("Invalid export directory", "error")
            return
        self._settings.setValue("default_export_dir", str(out_dir))
        self.toast("Default export directory updated", "success")

    def choose_default_export_dir(self) -> str:
        current = self.get_default_export_dir()
        chosen = QFileDialog.getExistingDirectory(
            self,
            "Choose Default Export Directory",
            str(current),
            QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks,
        )
        if chosen:
            self.set_default_export_dir(chosen)
            return str(pathlib.Path(chosen))
        return str(current)

    def _make_timestamped_export_dir(self, fmt: str) -> pathlib.Path:
        root = pathlib.Path(self.get_default_export_dir())
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        slug = (fmt or "export").strip().lower() or "export"
        base = root / f"{ts}_{slug}"
        out_dir = base
        idx = 1
        while out_dir.exists():
            out_dir = root / f"{ts}_{slug}_{idx}"
            idx += 1
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir

    def export_3d_model(self, meta_json: str):
        if self._model_export_busy:
            self.toast("An export is already running", "info")
            return

        try:
            meta = json.loads(meta_json) if isinstance(meta_json, str) else (meta_json or {})
        except Exception:
            meta = {}

        fmt = str(meta.get("format") or "").strip().lower()
        if fmt not in {"dae", "obj", "dxf", "soundplan"}:
            self.toast("Export failed", "error")
            print(f"[3D Export] Unsupported format payload: {fmt!r}")
            return

        out_dir = self._make_timestamped_export_dir(fmt)
        self._model_export_busy = True
        self.toast(f"Exporting {fmt.upper()}...", "info", 1800)

        def worker():
            try:
                result = export_model_package(meta, out_dir)
                QTimer.singleShot(0, lambda: self._on_3d_export_done(result, None))
            except Exception:
                tb = traceback.format_exc()
                QTimer.singleShot(0, lambda tb=tb: self._on_3d_export_done(None, tb))

        threading.Thread(target=worker, daemon=True).start()

    def _on_3d_export_done(self, result, err_traceback: str | None):
        self._model_export_busy = False

        if err_traceback:
            self.toast("3D export failed", "error")
            print("[3D Export] Failed with traceback:")
            print(err_traceback)
            return

        if not result:
            self.toast("3D export failed", "error")
            print("[3D Export] Export worker returned no result.")
            return

        logs = getattr(result, "logs", None)
        if isinstance(logs, list):
            for line in logs:
                print(f"[3D Export] {line}")

        target = result.output_path if getattr(result, "is_dir", False) else pathlib.Path(result.output_path)
        label = "SoundPLAN package" if getattr(result, "is_dir", False) else pathlib.Path(result.output_path).name
        self.toast(f"Export complete: {label}", "success", 2600)
        try:
            self._open_file_explorer(pathlib.Path(target))
        except Exception as e:
            print(f"[3D Export] Could not open explorer: {e}")

    def _open_file_explorer(self, target: pathlib.Path):
        target = pathlib.Path(target)
        if not target.exists():
            return
        if sys.platform.startswith("win"):
            if target.is_file():
                subprocess.Popen(["explorer", "/select,", str(target)])
            else:
                subprocess.Popen(["explorer", str(target)])
            return
        if sys.platform == "darwin":
            if target.is_file():
                subprocess.Popen(["open", "-R", str(target)])
            else:
                subprocess.Popen(["open", str(target)])
            return
        # Linux fallback
        path_for_open = target if target.is_dir() else target.parent
        subprocess.Popen(["xdg-open", str(path_for_open)])

    def _start_local_server(self, directory: pathlib.Path):
        handler = functools.partial(QuietHandler, directory=str(directory))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        host, port = httpd.server_address
        url = f"http://{host}:{port}"
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        return httpd, thread, url

    def closeEvent(self, event):
        # Prompt if there are unsaved changes.
        if self._project_dirty:
            res = QMessageBox.question(
                self,
                "Unsaved changes",
                "You have unsaved changes. Do you want to save before closing?",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.Yes,
            )
            if res == QMessageBox.Cancel:
                event.ignore()
                return
            if res == QMessageBox.Yes:
                if not self.save_project():
                    event.ignore()
                    return

        try:
            if getattr(self, "_httpd", None):
                self._httpd.shutdown()
                self._httpd.server_close()
        except Exception:
            pass
        super().closeEvent(event)

    def _projects_dir(self) -> pathlib.Path:
        desktop = QStandardPaths.writableLocation(QStandardPaths.DesktopLocation) or str(pathlib.Path.home())
        out_dir = pathlib.Path(desktop) / "Atlas Pro Projects"
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir

    def _update_window_title(self):
        if self._current_project_file:
            name = pathlib.Path(self._current_project_file).name
            prefix = "*" if self._project_dirty else ""
            self.setWindowTitle(f"Atlas Pro — {prefix}{name}")
        else:
            prefix = "*" if self._project_dirty else ""
            self.setWindowTitle(f"Atlas Pro{prefix}")

    def set_project_dirty(self, dirty: bool):
        dirty = bool(dirty)
        if dirty == self._project_dirty:
            return
        self._project_dirty = dirty
        self._update_window_title()

    def _autosave_if_needed(self):
        try:
            if not self._project_dirty:
                return
            # Always autosave to a predictable location to allow crash recovery.
            autosave_path = self._projects_dir() / "_autosave.lcs"
            self._write_project_file(str(autosave_path), quiet=True)
        except Exception:
            pass

    def _write_project_file(self, filename: str, quiet: bool = False):
        """Fetch current project JSON from JS and write it to disk."""
        def _on_payload(payload):
            if not payload:
                if not quiet:
                    self.toast("Export failed", "error")
                print("[Save Project] No project payload returned.")
                return

            try:
                data = payload if isinstance(payload, str) else json.dumps(payload)
            except Exception:
                if not quiet:
                    self.toast("Export failed", "error")
                print("[Save Project] Could not serialise project data.")
                return

            try:
                pathlib.Path(filename).write_text(data, encoding="utf-8")
            except Exception as e:
                if not quiet:
                    self.toast("Export failed", "error")
                print(f"[Save Project] Failed to save project: {e}")
                return

            if not quiet:
                if self.statusBar().isVisible():
                    self.statusBar().showMessage(f"Saved project: {filename}", 8000)
                self.toast("Saved project", "success")
                # Let the UI update its recent list (localStorage).
                self.run_js(f"window.onProjectFileSaved && window.onProjectFileSaved({json.dumps(filename)});")

            self._current_project_file = filename
            self.set_project_dirty(False)

        self.run_js("window.ProjectAPI && ProjectAPI.getProjectJSON ? ProjectAPI.getProjectJSON() : null;", _on_payload)

    def save_project(self) -> bool:
        """Save (overwrite) if a project file is active; otherwise fall back to Save As."""
        if not self._current_project_file:
            return self.save_project_as()
        self._write_project_file(self._current_project_file, quiet=False)
        return True

    def save_project_as(self) -> bool:
        settings = QSettings("Atlas Pro", "Atlas Pro")
        last_dir = settings.value("last_project_dir", str(self._projects_dir()))
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        default_path = str(pathlib.Path(last_dir) / f"project_{ts}.app")

        filename, _ = QFileDialog.getSaveFileName(
            self,
            "Save Atlas Pro Project",
            default_path,
            "Atlas Pro Project (*.app *.lcs *.atlaspro *.locus *.json);;All Files (*.*)",
        )
        if not filename:
            return False
        allowed_exts = (".app", ".lcs", ".atlaspro", ".locus", ".json")
        if not filename.lower().endswith(allowed_exts):
            filename += ".app"

        settings.setValue("last_project_dir", str(pathlib.Path(filename).parent))
        self._write_project_file(filename, quiet=False)
        return True

    def load_project(self):
        if self._project_dirty:
            res = QMessageBox.question(
                self,
                "Unsaved changes",
                "You have unsaved changes. Do you want to save before opening another project?",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.Yes,
            )
            if res == QMessageBox.Cancel:
                return
            if res == QMessageBox.Yes:
                if not self.save_project():
                    return

        settings = QSettings("Atlas Pro", "Atlas Pro")
        last_dir = settings.value("last_project_dir", str(self._projects_dir()))

        filename, _ = QFileDialog.getOpenFileName(
            self,
            "Open Atlas Pro Project",
            str(last_dir),
            "Atlas Pro Project (*.app *.lcs *.atlaspro *.locus *.json);;All Files (*.*)",
        )
        if not filename:
            return
        settings.setValue("last_project_dir", str(pathlib.Path(filename).parent))

        try:
            payload = pathlib.Path(filename).read_text(encoding="utf-8")
        except Exception as e:
            self.toast("Export failed", "error")
            print(f"[Load Project] Failed to read project file: {e}")
            return

        js = (
            "window.ProjectAPI && ProjectAPI.loadProjectJSON ? "
            f"ProjectAPI.loadProjectJSON({json.dumps(payload)}) : false;"
        )
        self.run_js(js, lambda ok: self._on_project_loaded(bool(ok), filename))

    def load_project_from_path(self, filename: str):
        if not filename:
            return
        if self._project_dirty:
            res = QMessageBox.question(
                self,
                "Unsaved changes",
                "You have unsaved changes. Do you want to save before opening another project?",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.Yes,
            )
            if res == QMessageBox.Cancel:
                return
            if res == QMessageBox.Yes:
                if not self.save_project():
                    return

        try:
            payload = pathlib.Path(filename).read_text(encoding="utf-8")
        except Exception as e:
            self.toast("Export failed", "error")
            print(f"[Load Project] Failed to read project file: {e}")
            return

        js = (
            "window.ProjectAPI && ProjectAPI.loadProjectJSON ? "
            f"ProjectAPI.loadProjectJSON({json.dumps(payload)}) : false;"
        )
        self.run_js(js, lambda ok: self._on_project_loaded(bool(ok), filename))

    def init_project(self):
        if self._project_dirty:
            res = QMessageBox.question(
                self,
                "Unsaved changes",
                "You have unsaved changes. Do you want to save before initialising a new project?",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.Yes,
            )
            if res == QMessageBox.Cancel:
                return
            if res == QMessageBox.Yes:
                if not self.save_project():
                    return

        empty = {
            "version": 6,
            "savedAt": datetime.now().isoformat(),
            "viewState": None,
            "drawData": { "type": "FeatureCollection", "features": [] },
            "viewMode": "default",
            "exportWithMargin": False,
            "exportDashedGrid": False,
            "showNorthArrow": True,
            "showScaleBar": True,
            "northStyle": "classic",
            "textDefaults": { "fontFamily": "Arial", "fontSize": 16, "color": "#111111", "lineColor": "#0f2ef2", "linkColors": True },
            "textData": [],
            "exportAreaView": None,
        }
        js = (
            "window.ProjectAPI && ProjectAPI.loadProjectJSON ? "
            f"ProjectAPI.loadProjectJSON({json.dumps(empty)}) : false;"
        )
        self.run_js(js, lambda ok: self._on_project_inited(bool(ok)))

    def _on_project_inited(self, ok: bool):
        if ok:
            self._current_project_file = None
            self.set_project_dirty(False)
            self._update_window_title()
            if self.statusBar().isVisible():
                self.statusBar().showMessage("Initialised new project", 5000)
            self.toast("Project initialised", "success")
            self.run_js("window.onProjectInitialised && window.onProjectInitialised();")
        else:
            self.toast("Export failed", "error")
            print("[Init Project] Failed to initialise project.")
    def _normalize_hidpi_image(self, img: QImage) -> QImage:
        """Force QImage to behave in pixel-space (devicePixelRatio==1) for consistent cropping/drawing on HiDPI."""
        try:
            dpr = float(img.devicePixelRatio())
        except Exception:
            dpr = 1.0
        if dpr and abs(dpr - 1.0) > 1e-6:
            img.setDevicePixelRatio(1.0)
        return img

    # ------------------------ Export: current viewport (1.8 aspect) ------------------------
    def export_image(self, to_clipboard: bool, with_margin: bool, dashed_grid: bool, show_north: bool, show_scale: bool):
        self.run_js(
            "window.ExportAPI && ExportAPI.isReady ? ExportAPI.isReady() : false;",
            lambda ready: self._begin_export(bool(ready), to_clipboard, with_margin, dashed_grid, show_north, show_scale),
        )

    def _begin_export(self, ready: bool, to_clipboard: bool, with_margin: bool, dashed_grid: bool, show_north: bool, show_scale: bool):
        if not ready:
            self.toast("Map is still loading. Try again in a moment.", "info")
            return

        self.run_js("ExportAPI.setScreenshotMode(true);")

        self.run_js(
            f"ExportAPI.prepareJSON({TARGET_ASPECT});",
            lambda state_json: self._on_export_prepared(state_json, to_clipboard, with_margin, dashed_grid, show_north, show_scale),
        )

    def _on_export_prepared(self, state_json, to_clipboard: bool, with_margin: bool, dashed_grid: bool, show_north: bool, show_scale: bool):
        try:
            payload = json.loads(state_json) if isinstance(state_json, str) else (state_json or {})
        except Exception:
            payload = {}

        if not payload.get("ok"):
            self._restore_after_export(None)
            self.toast("Export failed", "error")
            print(f"[Export] Export prepare failed: {payload.get('error') or 'unknown'}")
            return

        state = payload.get("state")

        self.run_js(
            f"ExportAPI.getSpecJSON({TARGET_ASPECT}, {EDGE_SAMPLES});",
            lambda spec_json: self._on_export_spec(state, spec_json, to_clipboard, with_margin, dashed_grid, show_north, show_scale),
        )

    def _on_export_spec(self, state, spec_json, to_clipboard: bool, with_margin: bool, dashed_grid: bool, show_north: bool, show_scale: bool):
        try:
            payload = json.loads(spec_json) if isinstance(spec_json, str) else (spec_json or {})
        except Exception:
            payload = {}

        if not payload.get("ok"):
            self._restore_after_export(state)
            msg = payload.get("message") or payload.get("error") or "unknown"
            self.toast("Export failed", "error")
            print(f"[Export] Export spec failed: {msg}")
            return

        spec = payload.get("spec")
        if not spec or "rect" not in spec:
            self._restore_after_export(state)
            self.toast("Export failed", "error")
            print("[Export] Export spec missing rect.")
            return

        QTimer.singleShot(
            EXPORT_DELAY_MS,
            lambda: self._do_grab(state, spec, to_clipboard, with_margin, dashed_grid, show_north, show_scale),
        )

    def _restore_after_export(self, state):
        try:
            self.run_js("ExportAPI.setScreenshotMode(false);")
            self.run_js(f"ExportAPI.restoreJSON({json.dumps(state) if state else 'null'});")
        except Exception:
            pass

    def _do_grab(self, state, spec: dict, to_clipboard: bool, with_margin: bool, dashed_grid: bool, show_north: bool, show_scale: bool):
        pixmap = self.view.grab()
        self._restore_after_export(state)

        if pixmap.isNull():
            self.toast("Export failed", "error")
            print("[Export] Failed to capture the web view.")
            return

        img = pixmap.toImage()

        img = self._normalize_hidpi_image(img)
        try:
            img = self._crop_to_export_rect(img, spec)
        except Exception as e:
            self.toast("Export failed", "error")
            print(f"[Export] Crop failed: {e}")
            return

        # NOTE: for viewport-capture we do not trust zoom metadata for scale drawing in Python.
        # (JS shows the live scale bar; detailed export draws it accurately in Python.)

        if with_margin:
            try:
                samples = spec.get("samples")
                img = self._add_bng_margin(img, samples, dashed_grid=dashed_grid)
            except Exception as e:
                self.toast("BNG frame failed (exported without BNG).", "warn", 3200)
                print(f"[Export] BNG frame failed (exported without BNG): {e}")

        if to_clipboard:
            QGuiApplication.clipboard().setImage(img)
            self.toast("Copied to clipboard", "success")
            return

        # Save-as dialogue (default to Pictures, remembering last choice)
        settings = QSettings("Atlas Pro", "Atlas Pro")
        last_dir = settings.value("last_export_dir", QStandardPaths.writableLocation(QStandardPaths.PicturesLocation))
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        suffix = "_BNG" if with_margin else ""
        default_name = f"map_{ts}_1p8{suffix}.png"
        default_path = str(pathlib.Path(str(last_dir)) / default_name)

        filename, _ = QFileDialog.getSaveFileName(
            self,
            "Save PNG",
            default_path,
            "PNG Images (*.png)",
        )
        if not filename:
            return
        if not filename.lower().endswith(".png"):
            filename += ".png"

        try:
            ok = img.save(filename, "PNG")
        except Exception as e:
            ok = False
            self.toast("Export failed", "error")
            print(f"[Save Image] Failed to save PNG: {e}")

        if ok:
            settings.setValue("last_export_dir", str(pathlib.Path(filename).parent))
            self.toast("Saved image", "success")
            print(f"[Save Image] Saved image: {filename}")
        else:
            self.toast("Export failed", "error")
            print("[Save Image] Failed to save PNG.")


    def _exports_dir(self) -> pathlib.Path:
        desktop = QStandardPaths.writableLocation(QStandardPaths.DesktopLocation) or str(pathlib.Path.home())
        out_dir = pathlib.Path(desktop) / "Atlas Pro Exports"
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir

    def _crop_to_export_rect(self, img: QImage, spec: dict) -> QImage:
        rect = spec["rect"]
        viewport_w = float(spec.get("viewportCssW") or 0)
        viewport_h = float(spec.get("viewportCssH") or 0)
        if viewport_w <= 0 or viewport_h <= 0:
            raise ValueError("Invalid viewport CSS dimensions")

        x = float(rect["x"])
        y = float(rect["y"])
        w = float(rect["w"])
        h = float(rect["h"])

        scale_x = img.width() / viewport_w
        scale_y = img.height() / viewport_h

        x_px = int(round(x * scale_x))
        y_px = int(round(y * scale_y))
        w_px = int(round(w * scale_x))
        h_px = int(round(h * scale_y))

        x_px = max(0, min(x_px, img.width() - 1))
        y_px = max(0, min(y_px, img.height() - 1))
        w_px = max(1, min(w_px, img.width() - x_px))
        h_px = max(1, min(h_px, img.height() - y_px))

        cropped = img.copy(x_px, y_px, w_px, h_px)

        return cropped

    # ------------------------ Export: selected area (normal + detailed trigger) ------------------------
    # ------------------------ Export: selected area (normal) ------------------------
    def export_area_png(self, to_clipboard: bool, detailed: bool, with_margin: bool, dashed_grid: bool, show_north: bool, show_scale: bool):
        if detailed:
            js_bool = "true" if to_clipboard else "false"
            self.run_js(
                f"window.AreaExportAPI && AreaExportAPI.exportDetailedToPython ? AreaExportAPI.exportDetailedToPython({js_bool}) : null;"
            )
            return
        # Simplified area export: crop to user selection rectangle (no stitching).
        self.run_js(
            "window.AreaExportAPI && AreaExportAPI.getSelectionSpecJSON ? AreaExportAPI.getSelectionSpecJSON(120) : JSON.stringify({ok:false,error:'no_api'});",
            lambda spec_json: self._begin_area_export_with_spec(spec_json, to_clipboard, with_margin, dashed_grid),
        )

    def _begin_area_export_with_spec(self, spec_json, to_clipboard: bool, with_margin: bool, dashed_grid: bool):
        try:
            payload = json.loads(spec_json) if isinstance(spec_json, str) else (spec_json or {})
        except Exception:
            payload = {}

        if not payload or not payload.get("ok") or not payload.get("spec"):
            self.toast("No export area selected.", "info")
            print(f"[Area export] Missing/invalid spec: {payload}")
            return

        spec = payload["spec"]

        # Enter screenshot mode to hide transient UI chrome (same as normal export).
        self.run_js("ExportAPI.setScreenshotMode(true);")

        QTimer.singleShot(
            EXPORT_DELAY_MS,
            lambda: self._do_area_grab(spec, to_clipboard, with_margin, dashed_grid),
        )

    def _do_area_grab(self, spec: dict, to_clipboard: bool, with_margin: bool, dashed_grid: bool):
        self._report_detailed_progress(0, "Preparing area export…", state="running", kind="area")
        pixmap = self.view.grab()
        self.run_js("ExportAPI.setScreenshotMode(false);")

        if pixmap.isNull():
            self.toast("Export failed", "error")
            self._report_detailed_progress(
                100,
                "Area export failed.",
                state="failed",
                auto_hide_ms=1400,
                kind="area",
            )
            print("[Area export] Failed to capture the web view.")
            return

        self._report_detailed_progress(28, "Captured map image. Cropping selection…", state="running", kind="area")
        img = pixmap.toImage()
        img = self._normalize_hidpi_image(img)

        try:
            img = self._crop_to_export_rect(img, spec)
        except Exception as e:
            self.toast("Export failed", "error")
            self._report_detailed_progress(
                100,
                "Area export failed while cropping.",
                state="failed",
                auto_hide_ms=1400,
                kind="area",
            )
            print(f"[Area export] Crop failed: {e}")
            return

        self._report_detailed_progress(62, "Selection cropped. Preparing overlays…", state="running", kind="area")
        if with_margin:
            try:
                self._report_detailed_progress(80, "Adding BNG frame and grid…", state="running", kind="area")
                samples = spec.get("samples")
                img = self._add_bng_margin(img, samples, dashed_grid=dashed_grid)
            except Exception as e:
                self.toast("BNG frame failed (exported without BNG).", "warn", 3200)
                print(f"[Area export] BNG frame failed (exported without BNG): {e}")

        if to_clipboard:
            QGuiApplication.clipboard().setImage(img)
            self.toast("Copied to clipboard", "success")
            self._report_detailed_progress(
                100,
                "Area export complete. Copied to clipboard.",
                state="done",
                auto_hide_ms=900,
                kind="area",
            )
            if self.statusBar().isVisible():
                self.statusBar().showMessage("Copied area export to clipboard", 5000)
            return

        self._report_detailed_progress(
            100,
            "Area export complete. Choose save location…",
            state="awaiting_save",
            kind="area",
        )
        QTimer.singleShot(140, lambda img=img, with_margin=with_margin: self._save_area_png_with_prompt(img, with_margin))

    def _save_area_png_with_prompt(self, img: QImage, with_margin: bool):
        settings = QSettings("Atlas Pro", "Atlas Pro")
        out_dir = settings.value("last_export_dir", str(self._exports_dir()))
        ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        suffix = "_BNG" if with_margin else ""
        default_name = f"Atlas Pro area_{ts}{suffix}.png"
        default_path = str(pathlib.Path(out_dir) / default_name)

        filename, _ = QFileDialog.getSaveFileName(
            self,
            "Save PNG",
            default_path,
            "PNG Images (*.png)",
        )
        if not filename:
            self._report_detailed_progress(
                100,
                "Area export cancelled.",
                state="cancelled",
                auto_hide_ms=700,
                kind="area",
            )
            return
        if not filename.lower().endswith(".png"):
            filename += ".png"

        try:
            ok = img.save(filename, "PNG")
        except Exception as e:
            ok = False
            self.toast("Export failed", "error")
            self._report_detailed_progress(
                100,
                "Failed to save area export.",
                state="failed",
                auto_hide_ms=1400,
                kind="area",
            )
            print(f"[Area export] Failed to save PNG: {e}")
            return

        if ok:
            settings.setValue("last_export_dir", str(pathlib.Path(filename).parent))
            self.toast("Saved image", "success")
            self._report_detailed_progress(
                100,
                "Area export saved.",
                state="done",
                auto_hide_ms=1000,
                kind="area",
            )
            if self.statusBar().isVisible():
                self.statusBar().showMessage(f"Saved area export: {filename}", 8000)
        else:
            self.toast("Export failed", "error")
            self._report_detailed_progress(
                100,
                "Failed to save area export.",
                state="failed",
                auto_hide_ms=1400,
                kind="area",
            )
            print("[Area export] Failed to save PNG.")

    def _on_area_png(self, data_url, to_clipboard: bool, with_margin: bool, dashed_grid: bool):
        if not data_url or not isinstance(data_url, str) or "base64," not in data_url:
            self.toast("No export area selected.", "info")
            print("[Area export] No selection (or export failed).")
            return

        try:
            b64 = data_url.split("base64,", 1)[1]
            raw = base64.b64decode(b64)
            img = QImage.fromData(raw, "PNG")
            img = self._normalize_hidpi_image(img)
        except Exception as e:
            self.toast("Export failed", "error")
            print(f"[Area export] Failed to decode PNG: {e}")
            return

        if img.isNull():
            self.toast("Export failed", "error")
            print("[Area export] Decoded image was empty.")
            return

        if with_margin:
            def got_spec(spec_json):
                spec = None
                try:
                    payload = json.loads(spec_json) if isinstance(spec_json, str) else (spec_json or {})
                    if payload.get("ok"):
                        spec = payload.get("spec") or {}
                except Exception:
                    spec = None

                if spec and spec.get("samples"):
                    try:
                        img2 = self._add_bng_margin(img, spec.get("samples"), dashed_grid=dashed_grid)
                    except Exception:
                        img2 = img
                else:
                    img2 = img

                self._finalise_area_export(img2, to_clipboard, with_margin)

            self.run_js(
                f"window.AreaExportAPI && AreaExportAPI.getSelectionSpecJSON ? AreaExportAPI.getSelectionSpecJSON({EDGE_SAMPLES}) : null;",
                got_spec,
            )
            return

        self._finalise_area_export(img, to_clipboard, with_margin)


    def _finalise_area_export(self, img: QImage, to_clipboard: bool, with_margin: bool):
        img = self._normalize_hidpi_image(img)

        if to_clipboard:
            QGuiApplication.clipboard().setImage(img)
            if self.statusBar().isVisible():
                self.statusBar().showMessage("Copied area export to clipboard", 5000)
            return

        out_dir = self._exports_dir()
        ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        default_name = f"Atlas Pro export_{ts}.png"
        default_path = str(pathlib.Path(out_dir) / default_name)

        filename, _ = QFileDialog.getSaveFileName(
            self,
            "Save PNG",
            default_path,
            "PNG Images (*.png)",
        )
        if not filename:
            return
        if not filename.lower().endswith(".png"):
            filename += ".png"

        try:
            ok = img.save(filename, "PNG")
        except Exception as e:
            ok = False
            self.toast("Export failed", "error")
            print(f"[Save Image] Failed to save PNG: {e}")

        if ok and self.statusBar().isVisible():
            self.statusBar().showMessage(f"Saved: {filename}", 6000)

    def begin_detailed_export(self, meta_json: str, to_clipboard: bool, with_margin: bool, dashed_grid: bool, show_north: bool, show_scale: bool):
        try:
            meta = json.loads(meta_json) if isinstance(meta_json, str) else (meta_json or {})
        except Exception:
            meta = {}

        if not meta.get("ok"):
            self.toast("Export failed", "error")
            print("[Detailed export] Meta was not OK.")
            return

        outW = int(meta.get("outW") or 0)
        outH = int(meta.get("outH") or 0)
        if outW <= 0 or outH <= 0:
            self.toast("Export failed", "error")
            print("[Detailed export] Invalid output size.")
            return

        if max(outW, outH) > DETAILED_MAX_EDGE_PX:
            self.toast("Export failed", "error")
            print(f"[Detailed export] Selection too large ({outW}×{outH}).")
            return

        canvas = QImage(outW, outH, QImage.Format_ARGB32)
        canvas.fill(0x00000000)

        self._detailed_session = {
            "meta": meta,
            "to_clipboard": to_clipboard,
            "with_margin": with_margin,
            "dashed_grid": dashed_grid,
            "show_north": show_north,
            "show_scale": show_scale,
            "canvas": canvas,
        }
        if self.statusBar().isVisible():
            self.statusBar().showMessage("Detailed export: stitching…", 4000)

    def push_detailed_chunk(self, b64_png: str, x: int, y: int):
        s = self._detailed_session
        if not s:
            return

        try:
            raw = base64.b64decode(b64_png)
            tile = QImage.fromData(raw, "PNG")
            tile = self._normalize_hidpi_image(tile)
        except Exception:
            return
        if tile.isNull():
            return

        p = QPainter(s["canvas"])
        try:
            p.drawImage(int(x), int(y), tile)
        finally:
            p.end()

    def finish_detailed_export(self):
        s = self._detailed_session
        self._detailed_session = None
        if not s:
            return

        meta = s["meta"]
        img = s["canvas"]
        dpi = 400
        dpm = int(dpi / 0.0254)
        img.setDotsPerMeterX(dpm)
        img.setDotsPerMeterY(dpm)

        # Add OS-like overlays (north + scale) AFTER stitch so they are crisp and correct.
        try:
            if s.get("show_north") or s.get("show_scale"):
                img = self._draw_os_overlays(
                    img,
                    zoom=float(meta.get("zoom") or DETAILED_EXPORT_ZOOM),
                    center_lat=float(meta.get("centerLat") or 51.0),
                    show_north=bool(s.get("show_north")),
                    show_scale=bool(s.get("show_scale")),
                    tile_size=512,
                )
        except Exception:
            pass

        # Optional BNG frame (uses the samples provided by JS)
        if s.get("with_margin"):
            try:
                samples = (meta.get("samples") or None)
                if samples:
                    img = self._add_bng_margin(img, samples, dashed_grid=bool(s.get("dashed_grid")))
            except Exception:
                pass

        if s["to_clipboard"]:
            QGuiApplication.clipboard().setImage(img)
            if self.statusBar().isVisible():
                self.statusBar().showMessage("Copied detailed export to clipboard", 6000)
            return

        out_dir = self._exports_dir()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        suffix = "_BNG" if s.get("with_margin") else ""
        default_path = str(out_dir / f"detailed_{ts}{suffix}.png")

        filename, _ = QFileDialog.getSaveFileName(
            self,
            "Save Detailed PNG",
            default_path,
            "PNG Images (*.png)",
        )
        if not filename:
            return
        if not filename.lower().endswith(".png"):
            filename += ".png"

        if img.save(str(filename), "PNG"):
            self.toast("Saved image", "success")
            if self.statusBar().isVisible():
                self.statusBar().showMessage(f"Saved: {filename}", 8000)
        else:
            self.toast("Export failed", "error")
            print("[Detailed export] Failed to save PNG.")

    def export_detailed_tiles(self, meta_json: str, to_clipboard: bool, with_margin: bool, dashed_grid: bool, show_north: bool, show_scale: bool):
        if self._detailed_tiles_busy:
            self.toast("Detailed export already running", "info")
            return

        self._report_detailed_progress(0, "Preparing detailed export…", state="running")

        try:
            meta = json.loads(meta_json) if isinstance(meta_json, str) else (meta_json or {})
        except Exception:
            meta = {}

        if not meta.get("ok"):
            self.toast("Export failed", "error")
            print("[Detailed tiles] Meta was not OK.")
            self._report_detailed_progress(100, "Export failed: invalid request.", state="failed", auto_hide_ms=1400)
            return

        bounds = meta.get("bounds") or {}
        try:
            min_lng = float(bounds.get("minLng"))
            max_lng = float(bounds.get("maxLng"))
            min_lat = float(bounds.get("minLat"))
            max_lat = float(bounds.get("maxLat"))
        except Exception:
            self.toast("Export failed", "error")
            print("[Detailed tiles] Invalid bounds.")
            self._report_detailed_progress(100, "Export failed: invalid bounds.", state="failed", auto_hide_ms=1400)
            return

        tile_template = str(meta.get("tileTemplate") or "")
        if not tile_template:
            self.toast("Export failed", "error")
            print("[Detailed tiles] Missing tile template.")
            self._report_detailed_progress(100, "Export failed: tile source missing.", state="failed", auto_hide_ms=1400)
            return

        try:
            zoom = float(meta.get("zoom") or DETAILED_EXPORT_ZOOM)
            tile_size = int(meta.get("tileSize") or 256)
        except Exception:
            zoom = float(DETAILED_EXPORT_ZOOM)
            tile_size = 256

        x0, y0 = self._lnglat_to_world_px(min_lng, max_lat, zoom, tile_size)
        x1, y1 = self._lnglat_to_world_px(max_lng, min_lat, zoom, tile_size)

        x_min = min(x0, x1)
        y_min = min(y0, y1)
        x_max = max(x0, x1)
        y_max = max(y0, y1)

        import math
        out_w = int(math.ceil(x_max - x_min))
        out_h = int(math.ceil(y_max - y_min))

        if out_w <= 0 or out_h <= 0:
            self.toast("Export failed", "error")
            print("[Detailed tiles] Invalid output size.")
            self._report_detailed_progress(100, "Export failed: invalid output size.", state="failed", auto_hide_ms=1400)
            return

        if max(out_w, out_h) > DETAILED_MAX_EDGE_PX:
            self.toast("Selection too large", "warn")
            print(f"[Detailed tiles] Selection too large ({out_w}×{out_h}).")
            self._report_detailed_progress(100, "Export failed: selection too large.", state="failed", auto_hide_ms=1600)
            return

        max_tile = max(0, (1 << int(zoom)) - 1)
        tile_x0 = max(0, min(max_tile, int(math.floor(x_min / tile_size))))
        tile_y0 = max(0, min(max_tile, int(math.floor(y_min / tile_size))))
        tile_x1 = max(0, min(max_tile, int(math.floor((x_max - 1) / tile_size))))
        tile_y1 = max(0, min(max_tile, int(math.floor((y_max - 1) / tile_size))))

        center_lat = float(meta.get("centerLat") or (min_lat + max_lat) / 2)
        total_tiles = max(1, (tile_x1 - tile_x0 + 1) * (tile_y1 - tile_y0 + 1))

        self._detailed_tiles_busy = True
        if self.statusBar().isVisible():
            self.statusBar().showMessage("Detailed export: fetching tiles…", 4000)

        def worker():
            try:
                img = QImage(out_w, out_h, QImage.Format_ARGB32)
                img.fill(0x00000000)
                self._report_detailed_progress(2, "Allocating output canvas…", state="running")

                painter = QPainter(img)
                try:
                    done_tiles = 0
                    last_emit_pct = -1
                    last_emit_at = 0.0
                    for ty in range(tile_y0, tile_y1 + 1):
                        for tx in range(tile_x0, tile_x1 + 1):
                            url = tile_template.format(z=int(zoom), x=tx, y=ty)
                            tile = self._fetch_tile_image(url)
                            if tile.isNull():
                                done_tiles += 1
                                pct = 4 + int((done_tiles / total_tiles) * 76)
                                now = time.monotonic()
                                if pct != last_emit_pct and (now - last_emit_at >= 0.08 or done_tiles == total_tiles):
                                    last_emit_pct = pct
                                    last_emit_at = now
                                    self._report_detailed_progress(
                                        pct,
                                        f"Downloading tiles… {done_tiles}/{total_tiles}",
                                        state="running",
                                    )
                                continue
                            if tile.width() != tile_size or tile.height() != tile_size:
                                tile = tile.scaled(tile_size, tile_size, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)

                            dx = int(round(tx * tile_size - x_min))
                            dy = int(round(ty * tile_size - y_min))
                            painter.drawImage(dx, dy, tile)
                            done_tiles += 1
                            pct = 4 + int((done_tiles / total_tiles) * 76)
                            now = time.monotonic()
                            if pct != last_emit_pct and (now - last_emit_at >= 0.08 or done_tiles == total_tiles):
                                last_emit_pct = pct
                                last_emit_at = now
                                self._report_detailed_progress(
                                    pct,
                                    f"Downloading tiles… {done_tiles}/{total_tiles}",
                                    state="running",
                                )
                finally:
                    painter.end()

                if show_north or show_scale:
                    self._report_detailed_progress(84, "Rendering north arrow / scale bar…", state="running")
                    img = self._draw_os_overlays(
                        img,
                        zoom=zoom,
                        center_lat=center_lat,
                        show_north=bool(show_north),
                        show_scale=bool(show_scale),
                        tile_size=tile_size,
                    )

                if with_margin:
                    self._report_detailed_progress(92, "Adding BNG frame and grid…", state="running")
                    samples = self._build_detailed_samples(x_min, y_min, x_max, y_max, out_w, out_h, zoom, tile_size)
                    if samples:
                        img = self._add_bng_margin(img, samples, dashed_grid=bool(dashed_grid))

                self._report_detailed_progress(99, "Finalizing export image…", state="running")
                QTimer.singleShot(0, lambda: self._finalise_detailed_tiles(img, to_clipboard, with_margin))
            except Exception as e:
                QTimer.singleShot(0, lambda: self._fail_detailed_tiles(str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def _fail_detailed_tiles(self, msg: str):
        self._detailed_tiles_busy = False
        self.toast("Export failed", "error")
        self._report_detailed_progress(100, "Detailed export failed.", state="failed", auto_hide_ms=1500)
        if msg:
            print(f"[Detailed tiles] {msg}")

    def _finalise_detailed_tiles(self, img: QImage, to_clipboard: bool, with_margin: bool):
        self._detailed_tiles_busy = False
        img = self._normalize_hidpi_image(img)
        dpi = 400
        dpm = int(dpi / 0.0254)
        img.setDotsPerMeterX(dpm)
        img.setDotsPerMeterY(dpm)

        if to_clipboard:
            QGuiApplication.clipboard().setImage(img)
            self._report_detailed_progress(100, "Detailed export complete. Copied to clipboard.", state="done", auto_hide_ms=900)
            if self.statusBar().isVisible():
                self.statusBar().showMessage("Copied detailed export to clipboard", 6000)
            return
        self._report_detailed_progress(100, "Detailed export complete. Choose save location…", state="awaiting_save")
        QTimer.singleShot(140, lambda img=img, with_margin=with_margin: self._save_detailed_tiles_with_prompt(img, with_margin))

    def _save_detailed_tiles_with_prompt(self, img: QImage, with_margin: bool):
        out_dir = self._exports_dir()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        suffix = "_BNG" if with_margin else ""
        default_path = str(out_dir / f"detailed_{ts}{suffix}.png")

        filename, _ = QFileDialog.getSaveFileName(
            self,
            "Save Detailed PNG",
            default_path,
            "PNG Images (*.png)",
        )
        if not filename:
            self._report_detailed_progress(100, "Detailed export cancelled.", state="cancelled", auto_hide_ms=700)
            return
        if not filename.lower().endswith(".png"):
            filename += ".png"

        if img.save(str(filename), "PNG"):
            self.toast("Saved image", "success")
            self._report_detailed_progress(100, "Detailed export saved.", state="done", auto_hide_ms=1000)
            if self.statusBar().isVisible():
                self.statusBar().showMessage(f"Saved: {filename}", 8000)
        else:
            self.toast("Export failed", "error")
            self._report_detailed_progress(100, "Failed to save detailed export.", state="failed", auto_hide_ms=1500)
            print("[Detailed tiles] Failed to save PNG.")

    def _fetch_tile_image(self, url: str) -> QImage:
        for _ in range(2):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "AtlasPro"})
                with urllib.request.urlopen(req, timeout=12) as resp:
                    raw = resp.read()
                img = QImage.fromData(raw)
                img = self._normalize_hidpi_image(img)
                return img
            except Exception:
                continue
        return QImage()

    def _lnglat_to_world_px(self, lng: float, lat: float, zoom: float, tile_size: int):
        import math
        scale = tile_size * (2 ** zoom)
        x = (lng + 180.0) / 360.0 * scale
        sin = math.sin(math.radians(lat))
        y = (0.5 - math.log((1 + sin) / (1 - sin)) / (4 * math.pi)) * scale
        return x, y

    def _world_px_to_lnglat(self, x: float, y: float, zoom: float, tile_size: int):
        import math
        scale = tile_size * (2 ** zoom)
        lng = (x / scale) * 360.0 - 180.0
        n = math.pi - 2 * math.pi * (y / scale)
        lat = math.degrees(math.atan(0.5 * (math.exp(n) - math.exp(-n))))
        return lng, lat

    def _build_detailed_samples(self, x0: float, y0: float, x1: float, y1: float, out_w: int, out_h: int, zoom: float, tile_size: int):
        if out_w <= 0 or out_h <= 0:
            return None

        n = max(30, EDGE_SAMPLES)
        top = []
        left = []

        for i in range(n + 1):
            t = i / n
            x = x0 + t * (x1 - x0)
            lng, lat = self._world_px_to_lnglat(x, y0, zoom, tile_size)
            top.append({"x": t * out_w, "lat": lat, "lon": lng})

        for i in range(n + 1):
            t = i / n
            y = y0 + t * (y1 - y0)
            lng, lat = self._world_px_to_lnglat(x0, y, zoom, tile_size)
            left.append({"y": t * out_h, "lat": lat, "lon": lng})

        return {"cssW": out_w, "cssH": out_h, "top": top, "left": left}

    # ------------------------ OS-like overlays: North + Scale ------------------------
    def _meters_per_pixel(self, lat_deg: float, zoom: float, tile_size: int = 512) -> float:
        import math
        lat = math.radians(lat_deg)
        tile_scale = max(1.0, float(tile_size) / 256.0)
        return (156543.03392804097 * math.cos(lat)) / (2 ** zoom) / tile_scale

    def _choose_scale(self, mpp: float, target_px: int = 140):
        """
        Return (total_m, seg_m, px_per_seg, seg_count, label_str)
        Uses OS-like totals: 10,20,30,50,100,200,300,500,1k,2k,5k...
        """
        import math

        candidates = [10, 20, 30, 50, 100, 200, 300, 500,
                      1000, 2000, 5000, 10000, 20000, 50000, 100000]

        def fmt(m):
            if m >= 1000:
                km = m / 1000.0
                if km >= 10:
                    return f"{km:.0f} km"
                return f"{km:.1f} km"
            return f"{int(m)} m"

        best = None
        best_err = 1e18
        for total_m in candidates:
            px = total_m / mpp
            if px < 80 or px > 220:
                continue
            err = abs(px - target_px)
            if err < best_err:
                best_err = err
                best = total_m

        if best is None:
            approx = target_px * mpp
            pow10 = 10 ** math.floor(math.log10(max(1.0, approx)))
            for mult in (1, 2, 3, 5, 10):
                cand = mult * pow10
                px = cand / mpp
                if 80 <= px <= 220:
                    best = cand
                    break
            if best is None:
                best = approx

        total_m = float(best)

        # Segment size rule to keep bar readable:
        # <=100m : 10m blocks (as requested)
        # <=500m : 50m blocks
        # >500m  : 100m blocks
        if total_m <= 100:
            seg_m = 10.0
        elif total_m <= 500:
            seg_m = 50.0
        else:
            seg_m = 100.0

        seg_count = max(1, int(round(total_m / seg_m)))
        total_m = seg_count * seg_m
        px_per_seg = total_m / mpp / seg_count
        label = fmt(total_m)

        return total_m, seg_m, px_per_seg, seg_count, label

    def _draw_os_overlays(self, img: QImage, zoom: float, center_lat: float, show_north: bool, show_scale: bool, tile_size: int = 512) -> QImage:
        out = QImage(img)  # copy
        p = QPainter(out)
        try:
            p.setRenderHint(QPainter.Antialiasing, True)
            p.setRenderHint(QPainter.TextAntialiasing, True)

            pad = 14
            scale = max(1.0, out.width() / 1400.0)

            # ---- North arrow (top-left) ----
            if show_north:
                # Slightly larger, centred crosshair (matches HTML overlay)
                r = int(round(20 * scale))
                cx = pad + r + int(round(8 * scale))
                cy = pad + r + int(round(6 * scale))

                # N above circle
                fontN = QFont()
                fontN.setBold(True)
                fontN.setPointSizeF(max(10.0, 11.0 * scale))
                p.setFont(fontN)
                p.setPen(QPen(QColor(0, 0, 0), 1))
                fmN = QFontMetricsF(fontN)
                twN = fmN.horizontalAdvance("N")
                p.drawText(cx - int(round(twN / 2)), pad + int(round(12 * scale)), "N")

                # circle outline (no fill)
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(QColor(0, 0, 0), max(1, int(round(2 * scale)))))
                p.drawEllipse(cx - r, cy - r, 2 * r, 2 * r)

                # crosshair (lighter)
                p.setPen(QPen(QColor(0, 0, 0, 180), max(1, int(round(1 * scale)))))
                p.drawLine(cx, cy - r, cx, cy + r)
                p.setPen(QPen(QColor(0, 0, 0, 130), max(1, int(round(1 * scale)))))
                p.drawLine(cx - r, cy, cx + r, cy)

                # thicker north segment (bold)
                p.setPen(QPen(QColor(0, 0, 0), max(2, int(round(3 * scale)))))
                p.drawLine(cx, cy, cx, cy - r)

            # ---- Scale bar (bottom-left) ----
            if show_scale:
                mpp = self._meters_per_pixel(center_lat, zoom, tile_size=tile_size)
                total_m, seg_m, px_per_seg, seg_count, label = self._choose_scale(mpp, target_px=140)

                x0 = pad
                y0 = out.height() - pad - int(round(16 * scale))
                bar_h = int(round(8 * scale))
                radius = int(round(7 * scale))

                # drop shadow
                shadow = QColor(0, 0, 0, 35)
                p.setPen(Qt.NoPen)
                p.setBrush(QBrush(shadow))
                total_px = int(round(seg_count * px_per_seg))
                p.drawRoundedRect(x0 + int(round(1 * scale)), y0 - bar_h + int(round(2 * scale)),
                                  total_px, bar_h, radius, radius)

                # bar segments
                p.setPen(QPen(QColor(0, 0, 0), max(1, int(round(1 * scale)))))
                for i in range(seg_count):
                    x = x0 + int(round(i * px_per_seg))
                    w = int(round(px_per_seg))
                    if i == seg_count - 1:
                        w = int(round(seg_count * px_per_seg)) - int(round((seg_count - 1) * px_per_seg))
                    fill = QColor(0, 0, 0) if (i % 2 == 0) else QColor(255, 255, 255)
                    p.setBrush(QBrush(fill))
                    p.drawRect(x, y0 - bar_h, w, bar_h)

                # rounded clipping outline
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(QColor(0, 0, 0), max(1, int(round(1 * scale)))))
                p.drawRoundedRect(x0, y0 - bar_h, total_px, bar_h, radius, radius)

                # labels
                font = QFont()
                font.setPointSizeF(max(9.0, 9.5 * scale))
                p.setFont(font)
                p.setPen(QPen(QColor(0, 0, 0), 1))
                p.drawText(x0, y0 + int(round(12 * scale)), "0")
                fm = QFontMetricsF(font)
                tw = fm.horizontalAdvance(label)
                p.drawText(x0 + total_px - int(round(tw)), y0 + int(round(12 * scale)), label)

        finally:
            p.end()
        return out

    # ------------------------ BNG conversion + margin rendering (unchanged) ------------------------
    def _wgs84_to_osgb36_e_n(self, lat_deg: float, lon_deg: float):
        import math
        a1 = 6378137.0
        b1 = 6356752.3141
        e2_1 = 1 - (b1 * b1) / (a1 * a1)

        lat = math.radians(lat_deg)
        lon = math.radians(lon_deg)

        sin_lat = math.sin(lat)
        cos_lat = math.cos(lat)
        sin_lon = math.sin(lon)
        cos_lon = math.cos(lon)

        nu1 = a1 / math.sqrt(1 - e2_1 * sin_lat * sin_lat)

        x1 = nu1 * cos_lat * cos_lon
        y1 = nu1 * cos_lat * sin_lon
        z1 = (nu1 * (1 - e2_1)) * sin_lat

        tx, ty, tz = -446.448, 125.157, -542.060
        rx_sec, ry_sec, rz_sec = -0.1502, -0.2470, -0.8421
        s_ppm = 20.4894

        rx = math.radians(rx_sec / 3600.0)
        ry = math.radians(ry_sec / 3600.0)
        rz = math.radians(rz_sec / 3600.0)
        s = 1 + s_ppm * 1e-6

        x2 = tx + s * x1 + (-rz) * y1 + (ry) * z1
        y2 = ty + (rz) * x1 + s * y1 + (-rx) * z1
        z2 = tz + (-ry) * x1 + (rx) * y1 + s * z1

        a = 6377563.396
        b = 6356256.909
        e2 = 1 - (b * b) / (a * a)

        p = (x2 * x2 + y2 * y2) ** 0.5
        lat2 = math.atan2(z2, p * (1 - e2))
        for _ in range(12):
            nu = a / math.sqrt(1 - e2 * math.sin(lat2) ** 2)
            lat2_new = math.atan2(z2 + e2 * nu * math.sin(lat2), p)
            if abs(lat2_new - lat2) < 1e-12:
                lat2 = lat2_new
                break
            lat2 = lat2_new
        lon2 = math.atan2(y2, x2)

        F0 = 0.9996012717
        lat0 = math.radians(49.0)
        lon0 = math.radians(-2.0)
        N0 = -100000.0
        E0 = 400000.0

        n = (a - b) / (a + b)
        sin_lat2 = math.sin(lat2)
        cos_lat2 = math.cos(lat2)
        tan_lat2 = math.tan(lat2)

        nu = a * F0 / math.sqrt(1 - e2 * sin_lat2 * sin_lat2)
        rho = a * F0 * (1 - e2) / (1 - e2 * sin_lat2 * sin_lat2) ** 1.5
        eta2 = nu / rho - 1

        Ma = (1 + n + (5/4)*n**2 + (5/4)*n**3) * (lat2 - lat0)
        Mb = (3*n + 3*n**2 + (21/8)*n**3) * math.sin(lat2 - lat0) * math.cos(lat2 + lat0)
        Mc = ((15/8)*n**2 + (15/8)*n**3) * math.sin(2*(lat2 - lat0)) * math.cos(2*(lat2 + lat0))
        Md = (35/24)*n**3 * math.sin(3*(lat2 - lat0)) * math.cos(3*(lat2 + lat0))
        M = b * F0 * (Ma - Mb + Mc - Md)

        dlon = lon2 - lon0

        I = M + N0
        II = nu / 2 * sin_lat2 * cos_lat2
        III = nu / 24 * sin_lat2 * cos_lat2**3 * (5 - tan_lat2**2 + 9*eta2)
        IIIA = nu / 720 * sin_lat2 * cos_lat2**5 * (61 - 58*tan_lat2**2 + tan_lat2**4)

        IV = nu * cos_lat2
        V = nu / 6 * cos_lat2**3 * (nu / rho - tan_lat2**2)
        VI = nu / 120 * cos_lat2**5 * (5 - 18*tan_lat2**2 + tan_lat2**4 + 14*eta2 - 58*tan_lat2**2 * eta2)

        N = I + II*dlon**2 + III*dlon**4 + IIIA*dlon**6
        E = E0 + IV*dlon + V*dlon**3 + VI*dlon**5
        return E, N

    def _nice_step(self, span: float, target_ticks: int = 10) -> float:
        import math
        if span <= 0:
            return 100.0
        raw = span / max(1, target_ticks)
        exp = 10 ** math.floor(math.log10(raw))
        best = None
        best_err = 1e99
        for mult in (1, 2, 5, 10):
            step = mult * exp
            err = abs(span / step - target_ticks)
            if err < best_err:
                best_err = err
                best = step
        return float(best or (10 * exp))

    def _fit_linear(self, xs, ys):
        n = len(xs)
        if n < 2:
            return None
        sx = sum(xs); sy = sum(ys)
        sxx = sum(x*x for x in xs)
        sxy = sum(x*y for x, y in zip(xs, ys))
        denom = (n * sxx - sx * sx)
        if abs(denom) < 1e-9:
            return None
        a = (n * sxy - sx * sy) / denom
        b = (sy - a * sx) / n
        return a, b

    def _add_bng_margin(self, img: QImage, samples: dict, dashed_grid: bool = True) -> QImage:
        if not samples:
            return img

        css_w = float(samples.get("cssW") or 0)
        css_h = float(samples.get("cssH") or 0)
        top = samples.get("top") or []
        left = samples.get("left") or []
        if css_w <= 0 or css_h <= 0 or len(top) < 2 or len(left) < 2:
            return img

        img_w, img_h = img.width(), img.height()
        sx = img_w / css_w
        sy = img_h / css_h
        s = min(sx, sy)

        margin = int(round(34 * s))
        tick_len = int(round(7 * s))
        pad = int(round(6 * s))

        out = QImage(img_w + 2 * margin, img_h + 2 * margin, QImage.Format_ARGB32)
        out.fill(0xFFFFFFFF)

        top_x, top_E = [], []
        for pt in top:
            x = float(pt["x"])
            E, _ = self._wgs84_to_osgb36_e_n(float(pt["lat"]), float(pt["lon"]))
            top_x.append(x)
            top_E.append(E)

        left_y, left_N = [], []
        for pt in left:
            y = float(pt["y"])
            _, N = self._wgs84_to_osgb36_e_n(float(pt["lat"]), float(pt["lon"]))
            left_y.append(y)
            left_N.append(N)

        fitE = self._fit_linear(top_x, top_E)
        fitN = self._fit_linear(left_y, left_N)
        if not fitE or not fitN:
            return img

        aE, bE = fitE
        aN, bN = fitN

        import math
        E0 = aE * 0.0 + bE
        E1 = aE * css_w + bE
        N0 = aN * 0.0 + bN
        N1 = aN * css_h + bN

        minE, maxE = (min(E0, E1), max(E0, E1))
        minN, maxN = (min(N0, N1), max(N0, N1))

        stepE = self._nice_step(maxE - minE, TARGET_TICKS)
        stepN = self._nice_step(maxN - minN, TARGET_TICKS)

        firstE = math.ceil(minE / stepE) * stepE
        lastE  = math.floor(maxE / stepE) * stepE
        firstN = math.ceil(minN / stepN) * stepN
        lastN  = math.floor(maxN / stepN) * stepN

        e_ticks = []
        v = firstE
        while v <= lastE + 0.1 * stepE:
            e_ticks.append(int(round(v)))
            v += stepE

        n_ticks = []
        v = firstN
        while v <= lastN + 0.1 * stepN:
            n_ticks.append(int(round(v)))
            v += stepN

        p = QPainter(out)
        try:
            p.drawImage(margin, margin, img)

            pen_border = QPen(QColor(0, 0, 0))
            pen_border.setWidth(max(1, int(round(1 * s))))

            pen_tick = QPen(QColor(0, 0, 0))
            pen_tick.setWidth(max(1, int(round(1 * s))))

            pen_grid = QPen(QColor(0, 0, 0, 70))
            pen_grid.setWidth(max(1, int(round(1 * s))))
            pen_grid.setStyle(Qt.DashLine)

            font = QFont()
            font.setPointSizeF(max(8.0, 9.0 * s))
            p.setFont(font)
            fm = QFontMetricsF(font)

            p.setPen(pen_border)
            p.drawRect(margin, margin, img_w, img_h)

            def x_from_E(E):
                if abs(aE) < 1e-9:
                    return None
                return (E - bE) / aE

            def y_from_N(N):
                if abs(aN) < 1e-9:
                    return None
                return (N - bN) / aN

            e_draw = []
            for E in e_ticks:
                x_css = x_from_E(float(E))
                if x_css is None or x_css < 0 or x_css > css_w:
                    continue
                x_img = x_css * sx
                x_px = margin + int(round(x_img))
                e_draw.append((x_px, int(E)))
            e_draw.sort(key=lambda t: t[0])

            last_top_right = -1e9
            last_bot_right = -1e9
            min_label_gap = max(6 * s, 4)

            for x, E in e_draw:
                p.setPen(pen_tick)
                p.drawLine(x, margin, x, margin - tick_len)
                p.drawLine(x, margin + img_h, x, margin + img_h + tick_len)

                if dashed_grid:
                    p.setPen(pen_grid)
                    p.drawLine(x, margin, x, margin + img_h)

                label = f"{E:d}"
                w = fm.horizontalAdvance(label)
                lx = x - w / 2

                if (lx > last_top_right + min_label_gap) and (lx + w) < (margin + img_w + margin):
                    p.setPen(pen_tick)
                    p.drawText(int(lx), margin - tick_len - pad, label)
                    last_top_right = lx + w

                if (lx > last_bot_right + min_label_gap) and (lx + w) < (margin + img_w + margin):
                    p.setPen(pen_tick)
                    p.drawText(int(lx), margin + img_h + tick_len + int(12 * s), label)
                    last_bot_right = lx + w

            n_draw = []
            for N in n_ticks:
                y_css = y_from_N(float(N))
                if y_css is None or y_css < 0 or y_css > css_h:
                    continue
                y_img = y_css * sy
                y_px = margin + int(round(y_img))
                n_draw.append((y_px, int(N)))
            n_draw.sort(key=lambda t: t[0])

            last_left_y = -1e9
            last_right_y = -1e9
            min_y_gap = max(18 * s, 10)

            for y, N in n_draw:
                p.setPen(pen_tick)
                p.drawLine(margin, y, margin - tick_len, y)
                p.drawLine(margin + img_w, y, margin + img_w + tick_len, y)

                if dashed_grid:
                    p.setPen(pen_grid)
                    p.drawLine(margin, y, margin + img_w, y)

                label = f"{N:d}"

                if y > last_left_y + min_y_gap:
                    p.setPen(pen_tick)
                    p.save()
                    px = margin - tick_len - pad
                    py = y
                    p.translate(px, py)
                    p.rotate(-90)
                    tw = fm.horizontalAdvance(label)
                    p.drawText(int(-tw / 2), 0, label)
                    p.restore()
                    last_left_y = y

                if y > last_right_y + min_y_gap:
                    p.setPen(pen_tick)
                    p.save()
                    px = margin + img_w + tick_len + pad
                    py = y
                    p.translate(px, py)
                    p.rotate(90)
                    tw = fm.horizontalAdvance(label)
                    p.drawText(int(-tw / 2), 0, label)
                    p.restore()
                    last_right_y = y
        finally:
            p.end()

        return out


def main():
    app = QApplication(sys.argv)
    splash = AtlasProSplashScreen()
    splash.center_on_primary()
    splash.set_status("Configuring main window...")
    splash.set_progress(8)
    splash.show()

    state = {"win": None}

    def bootstrap_main_window():
        win = OSVectorMapWindow()
        state["win"] = win

        win.show()
        win.raise_()
        win.activateWindow()

    # Keep startup messaging on splash while the app intentionally waits.
    QTimer.singleShot(1200, lambda: (splash.set_status("Loading map services..."), splash.set_progress(36)))
    QTimer.singleShot(3000, lambda: (splash.set_status("Preparing workspace..."), splash.set_progress(82)))
    QTimer.singleShot(4700, lambda: (splash.set_status("Ready"), splash.set_progress(100)))

    # Only create/show the main window after splash fully exits.
    splash.finish(on_closed=bootstrap_main_window)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
