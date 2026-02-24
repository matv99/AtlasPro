import sys
import os
import json
import base64
import pathlib
import threading
import functools
import urllib.request
import urllib.error
import math
import time
from queue import Queue, Empty
from datetime import datetime
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

from PySide6.QtCore import QSettings, QObject, Slot, QUrl, QTimer, Qt, QStandardPaths, QRectF, QCoreApplication, Signal
from PySide6.QtGui import (
    QGuiApplication,
    QImage,
    QIcon,
    QPainter,
    QPen,
    QFont,
    QColor,
    QFontMetricsF,
    QBrush,
    QDesktopServices,
)
from PySide6.QtWidgets import QApplication, QMainWindow, QMessageBox, QFileDialog, QDialog, QVBoxLayout, QLabel, QProgressBar, QPushButton, QHBoxLayout
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
from PySide6.QtWebChannel import QWebChannel

from planning_lookup import resolve_planning_lookup
from app_paths import app_path, app_root
from model_export import build_model_data, build_preview_scene, export_dae, export_obj, export_dxf_3d, write_soundplan_package
from ngd_features_capture import capture_ngd_features_for_export
from vector_tile_decode import capture_os_features_for_export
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
DETAILED_MAX_EDGE_PX = 16384  # safety clamp


def _set_windows_app_id() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AtlasPro.App")
    except Exception:
        pass


def _force_light_title_bar(widget) -> None:
    if os.name != "nt" or widget is None:
        return
    try:
        import ctypes

        hwnd = int(widget.winId())
        if hwnd == 0:
            return
        dwmapi = ctypes.windll.dwmapi
        value = ctypes.c_int(0)  # 0 => force light caption buttons/titlebar on Windows
        cb = ctypes.sizeof(value)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (+ older fallback id)
            try:
                dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), ctypes.c_uint(attr), ctypes.byref(value), ctypes.c_uint(cb))
            except Exception:
                pass
    except Exception:
        pass


class ExportProgressDialog(QDialog):
    cancelled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("3D Export")
        self.setWindowModality(Qt.ApplicationModal)
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        self.setMinimumWidth(360)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 12)
        layout.setSpacing(10)

        self._title = QLabel("Preparing 3D Export", self)
        self._title.setObjectName("ep_title")
        layout.addWidget(self._title)

        self._label = QLabel("Preparing export...", self)
        self._label.setObjectName("ep_label")
        self._label.setWordWrap(True)
        self._label.setTextInteractionFlags(Qt.NoTextInteraction)
        layout.addWidget(self._label)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        self._bar = QProgressBar(self)
        self._bar.setRange(0, 100)
        self._bar.setValue(1)
        self._bar.setTextVisible(False)
        self._bar.setObjectName("ep_bar")
        row.addWidget(self._bar, 1)
        self._pct = QLabel("1%", self)
        self._pct.setObjectName("ep_pct")
        self._pct.setMinimumWidth(38)
        self._pct.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(self._pct, 0)
        layout.addLayout(row)

        self._cancel = QPushButton("Force Stop", self)
        self._cancel.setObjectName("ep_cancel")
        self._cancel.clicked.connect(self.cancelled.emit)
        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 2, 0, 0)
        btn_row.addStretch(1)
        btn_row.addWidget(self._cancel, 0)
        layout.addLayout(btn_row)

        self.setStyleSheet(
            """
            QDialog {
                background: rgba(247, 249, 253, 245);
            }
            QLabel#ep_title {
                color: #121a28;
                font-size: 14px;
                font-weight: 700;
                letter-spacing: 0.15px;
            }
            QLabel#ep_label {
                color: rgba(17, 27, 44, 0.84);
                font-size: 12px;
                font-weight: 500;
            }
            QLabel#ep_pct {
                color: rgba(17, 27, 44, 0.72);
                font-size: 11px;
                font-weight: 700;
            }
            QProgressBar#ep_bar {
                border: 1px solid rgba(15, 46, 242, 0.18);
                border-radius: 6px;
                background: rgba(15, 46, 242, 0.08);
                min-height: 12px;
                max-height: 12px;
            }
            QProgressBar#ep_bar::chunk {
                border-radius: 5px;
                background: qlineargradient(
                    x1:0, y1:0, x2:1, y2:0,
                    stop:0 rgba(15, 46, 242, 0.94),
                    stop:1 rgba(61, 104, 255, 0.94)
                );
            }
            QPushButton#ep_cancel {
                color: #ffffff;
                background: #1f2f5f;
                border: 1px solid rgba(10, 18, 44, 0.44);
                border-radius: 8px;
                padding: 6px 12px;
                font-size: 12px;
                font-weight: 700;
            }
            QPushButton#ep_cancel:hover {
                background: #263c7e;
            }
            QPushButton#ep_cancel:pressed {
                background: #1a2a56;
            }
            """
        )

    def showEvent(self, event):
        super().showEvent(event)
        _force_light_title_bar(self)

    def setLabelText(self, text: str):
        msg = str(text or "").strip()
        if not msg:
            msg = "Preparing export..."
        self._label.setText(msg)

    def setValue(self, value: int):
        pct = max(0, min(100, int(value)))
        self._bar.setValue(pct)
        self._pct.setText(f"{pct}%")

    def setCancelButtonText(self, text: str):
        self._cancel.setText(str(text or "Force Stop"))

class WebPage(QWebEnginePage):
    def javaScriptConsoleMessage(self, level, message, line_number, source_id):
        lvl = {0: "INFO", 1: "WARN", 2: "ERROR"}.get(level, str(level))
        print(f"[JS {lvl}] {message} ({source_id}:{line_number})")


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        def _client_gone(exc: Exception) -> bool:
            return isinstance(exc, (BrokenPipeError, ConnectionAbortedError, ConnectionResetError))

        if self.path.startswith("/os-proxy"):
            from urllib.parse import urlparse, parse_qs, quote, urlencode, parse_qsl, urlunsplit
            try:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query or "")
                # parse_qs already percent-decodes; do not unquote again.
                target = (qs.get("url", [""])[0] or "").strip()
                u = urlparse(target)
                if u.scheme not in ("http", "https") or (u.netloc or "").lower() != "api.os.uk":
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self.wfile.write(b'{"ok":false,"error":"invalid_target"}')
                    return

                # Normalize unsafe characters (e.g., font paths with spaces) before forwarding.
                safe_path = quote(u.path or "", safe="/._-~")
                safe_query = urlencode(parse_qsl(u.query or "", keep_blank_values=True), doseq=True)
                target = urlunsplit((u.scheme, u.netloc, safe_path, safe_query, ""))

                req = urllib.request.Request(
                    target,
                    headers={
                        "User-Agent": "AtlasPro/1.0",
                        "Accept": "*/*",
                    },
                )
                body = b""
                ctype = "application/octet-stream"
                cenc = None
                cache = None
                status = 200
                last_err: Exception | None = None
                for attempt in range(3):
                    try:
                        with urllib.request.urlopen(req, timeout=20) as resp:
                            body = resp.read()
                            ctype = resp.headers.get("Content-Type", "application/octet-stream")
                            cenc = resp.headers.get("Content-Encoding")
                            cache = resp.headers.get("Cache-Control")
                            status = int(getattr(resp, "status", 200) or 200)
                        last_err = None
                        break
                    except urllib.error.HTTPError as he:
                        status = int(getattr(he, "code", 502) or 502)
                        try:
                            body = he.read() or b""
                        except Exception:
                            body = b""
                        ctype = he.headers.get("Content-Type", "application/json") if getattr(he, "headers", None) else "application/json"
                        cenc = he.headers.get("Content-Encoding") if getattr(he, "headers", None) else None
                        cache = he.headers.get("Cache-Control") if getattr(he, "headers", None) else None
                        last_err = he
                        if status in (429, 500, 502, 503, 504) and attempt < 2:
                            time.sleep(0.25 * (2 ** attempt))
                            continue
                        break
                    except Exception as e:
                        last_err = e
                        if attempt < 2:
                            time.sleep(0.25 * (2 ** attempt))
                            continue
                        raise

                if last_err is not None and isinstance(last_err, urllib.error.HTTPError):
                    # Upstream returned an HTTP status even after retries: pass it through transparently.
                    self.send_response(status)
                    self.send_header("Content-Type", ctype or "application/json")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    if cenc:
                        self.send_header("Content-Encoding", cenc)
                    if cache:
                        self.send_header("Cache-Control", cache)
                    self.end_headers()
                    try:
                        self.wfile.write(body)
                    except Exception as e:
                        if _client_gone(e):
                            return
                        raise
                    return

                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Access-Control-Allow-Origin", "*")
                if cenc:
                    self.send_header("Content-Encoding", cenc)
                if cache:
                    self.send_header("Cache-Control", cache)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except Exception as e:
                    if _client_gone(e):
                        return
                    raise
                return
            except Exception as e:
                if _client_gone(e):
                    return
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                try:
                    self.end_headers()
                    msg = json.dumps({"ok": False, "error": "os_proxy_failed", "detail": str(e)}).encode("utf-8")
                    self.wfile.write(msg)
                except Exception as e2:
                    if _client_gone(e2):
                        return
                    raise
                return
        if self.path.startswith("/reverse-proxy"):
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
                    self.wfile.write(b'{"ok":false,"error":"missing lat/lon"}')
                    return

                payload = {}
                try:
                    url = (
                        "https://nominatim.openstreetmap.org/reverse"
                        f"?format=json&addressdetails=1&namedetails=1&extratags=1&zoom=18&lat={lat}&lon={lon}"
                    )
                    req = urllib.request.Request(url, headers={"User-Agent": "AtlasPro/1.0"})
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        raw = resp.read()
                    payload = json.loads(raw.decode("utf-8"))
                except Exception:
                    try:
                        url = (
                            "http://nominatim.openstreetmap.org/reverse"
                            f"?format=json&addressdetails=1&namedetails=1&extratags=1&zoom=18&lat={lat}&lon={lon}"
                        )
                        req = urllib.request.Request(url, headers={"User-Agent": "AtlasPro/1.0"})
                        with urllib.request.urlopen(req, timeout=10) as resp:
                            raw = resp.read()
                        payload = json.loads(raw.decode("utf-8"))
                    except Exception:
                        payload = {}

                out = {
                    "ok": bool(payload),
                    "display_name": payload.get("display_name", "") if isinstance(payload, dict) else "",
                    "name": payload.get("name", "") if isinstance(payload, dict) else "",
                    "type": payload.get("type", "") if isinstance(payload, dict) else "",
                    "address": payload.get("address", {}) if isinstance(payload, dict) else {},
                }
                data = json.dumps(out).encode("utf-8")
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
                msg = json.dumps({"ok": False, "error": "reverse_proxy_failed", "detail": str(e)}).encode("utf-8")
                self.wfile.write(msg)
                return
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

                data = json.dumps({"address": {"postcode": postcode}}).encode("utf-8")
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
        
        self._settings = QSettings('Polaris', 'Atlas Pro')
        self._last_export_dir = self._settings.value('last_export_dir', QStandardPaths.writableLocation(QStandardPaths.PicturesLocation))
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
            target = QUrl((url or "").strip())
            if not target.isValid():
                return
            if target.scheme().lower() not in {"http", "https"}:
                return
            QDesktopServices.openUrl(target)
        except Exception:
            return

    @Slot(str)
    def copyTextToClipboard(self, text: str):
        try:
            QGuiApplication.clipboard().setText(str(text or ""))
        except Exception:
            return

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

    @Slot(str)
    def export3DModel(self, meta_json: str):
        self._w.export_3d_model(meta_json)

    @Slot(str)
    def request3DPreview(self, meta_json: str):
        self._w.request_3d_preview(meta_json)

    @Slot(str)
    def setDefaultExportDir(self, path: str):
        self._w.set_default_export_dir(path)

    @Slot(result=str)
    def getDefaultExportDir(self) -> str:
        return str(self._w.default_export_dir())

    @Slot(result=str)
    def chooseDefaultExportDir(self) -> str:
        return self._w.choose_default_export_dir()


class OSVectorMapWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Atlas Pro")
        self.resize(1200, 800)
        self.setMinimumSize(1120, 640)
        icon_path = app_path("assets", "icons", "atlaspro.ico")
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))

        self._base_dir = app_root()
        self._map_ready = False

        self._detailed_session = None  # holds stitch state
        self._detailed_tiles_busy = False
        self._export3d_job = None
        self._preview3d_job = None
        self._preview3d_seq = 0
        self._capture3d_cache = {}
        self._capture3d_cache_ttl_s = 180.0
        self._capture3d_cache_lock = threading.Lock()
        self._model3d_cache = {}
        self._model3d_cache_ttl_s = 180.0
        self._model3d_cache_lock = threading.Lock()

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

    def showEvent(self, event):
        super().showEvent(event)
        _force_light_title_bar(self)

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
        settings = QSettings("Polaris", "Atlas Pro")
        last_dir = settings.value("last_export_dir", str(self.default_export_dir()))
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
        return self.default_export_dir()

    def _documents_default_export_dir(self) -> pathlib.Path:
        docs = QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation) or str(pathlib.Path.home())
        out_dir = pathlib.Path(docs) / "Atlas Pro"
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir

    def default_export_dir(self) -> pathlib.Path:
        settings = QSettings("Atlas Pro", "Atlas Pro")
        raw = settings.value("default_export_dir", "")
        if raw:
            try:
                p = pathlib.Path(str(raw)).expanduser()
                p.mkdir(parents=True, exist_ok=True)
                return p
            except Exception:
                pass
        p = self._documents_default_export_dir()
        settings.setValue("default_export_dir", str(p))
        return p

    def set_default_export_dir(self, path: str):
        settings = QSettings("Atlas Pro", "Atlas Pro")
        target = str(path or "").strip()
        if not target:
            p = self._documents_default_export_dir()
            settings.setValue("default_export_dir", str(p))
            return
        try:
            p = pathlib.Path(target).expanduser()
            if not p.is_absolute():
                t_low = target.lower().replace("/", "\\").strip()
                if t_low.startswith("documents\\") or t_low == "documents":
                    docs = pathlib.Path(QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation) or str(pathlib.Path.home()))
                    rel = target.split("\\", 1)[1] if "\\" in target else ""
                    p = (docs / rel) if rel else docs
                else:
                    p = (self._documents_default_export_dir() / target).resolve()
            p.mkdir(parents=True, exist_ok=True)
            settings.setValue("default_export_dir", str(p))
        except Exception as e:
            print(f"[Prefs] Invalid export folder '{target}': {e}")

    def choose_default_export_dir(self) -> str:
        base = str(self.default_export_dir())
        folder = QFileDialog.getExistingDirectory(self, "Choose default export folder", base)
        if not folder:
            return ""
        self.set_default_export_dir(folder)
        return str(self.default_export_dir())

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
        pixmap = self.view.grab()
        self.run_js("ExportAPI.setScreenshotMode(false);")

        if pixmap.isNull():
            self.toast("Export failed", "error")
            print("[Area export] Failed to capture the web view.")
            return

        img = pixmap.toImage()
        img = self._normalize_hidpi_image(img)

        try:
            img = self._crop_to_export_rect(img, spec)
        except Exception as e:
            self.toast("Export failed", "error")
            print(f"[Area export] Crop failed: {e}")
            return

        if with_margin:
            try:
                samples = spec.get("samples")
                img = self._add_bng_margin(img, samples, dashed_grid=dashed_grid)
            except Exception as e:
                self.toast("BNG frame failed (exported without BNG).", "warn", 3200)
                print(f"[Area export] BNG frame failed (exported without BNG): {e}")

        if to_clipboard:
            QGuiApplication.clipboard().setImage(img)
            self.toast("Copied to clipboard", "success")
            if self.statusBar().isVisible():
                self.statusBar().showMessage("Copied area export to clipboard", 5000)
            return

        settings = QSettings("Atlas Pro", "Atlas Pro")
        out_dir = settings.value("last_export_dir", str(self.default_export_dir()))
        ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        default_name = f"Atlas Pro area_{ts}.png"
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
            print(f"[Area export] Failed to save PNG: {e}")

        if ok:
            settings.setValue("last_export_dir", str(pathlib.Path(filename).parent))
            self.toast("Saved image", "success")
            if self.statusBar().isVisible():
                self.statusBar().showMessage(f"Saved area export: {filename}", 8000)
    def _on_area_png(self, data_url, to_clipboard: bool, with_margin: bool, dashed_grid: bool):
        if not data_url or not isinstance(data_url, str) or "base64," not in data_url:
            self.toast("Area and DXF Export (Coming soon...)", "info")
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

        try:
            meta = json.loads(meta_json) if isinstance(meta_json, str) else (meta_json or {})
        except Exception:
            meta = {}

        if not meta.get("ok"):
            self.toast("Export failed", "error")
            print("[Detailed tiles] Meta was not OK.")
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
            return

        tile_template = str(meta.get("tileTemplate") or "")
        if not tile_template:
            self.toast("Export failed", "error")
            print("[Detailed tiles] Missing tile template.")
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
            return

        if max(out_w, out_h) > DETAILED_MAX_EDGE_PX:
            self.toast("Selection too large", "warn")
            print(f"[Detailed tiles] Selection too large ({out_w}×{out_h}).")
            return

        max_tile = max(0, (1 << int(zoom)) - 1)
        tile_x0 = max(0, min(max_tile, int(math.floor(x_min / tile_size))))
        tile_y0 = max(0, min(max_tile, int(math.floor(y_min / tile_size))))
        tile_x1 = max(0, min(max_tile, int(math.floor((x_max - 1) / tile_size))))
        tile_y1 = max(0, min(max_tile, int(math.floor((y_max - 1) / tile_size))))

        center_lat = float(meta.get("centerLat") or (min_lat + max_lat) / 2)

        self._detailed_tiles_busy = True
        if self.statusBar().isVisible():
            self.statusBar().showMessage("Detailed export: fetching tiles…", 4000)

        def worker():
            try:
                img = QImage(out_w, out_h, QImage.Format_ARGB32)
                img.fill(0x00000000)

                painter = QPainter(img)
                try:
                    for ty in range(tile_y0, tile_y1 + 1):
                        for tx in range(tile_x0, tile_x1 + 1):
                            url = tile_template.format(z=int(zoom), x=tx, y=ty)
                            tile = self._fetch_tile_image(url)
                            if tile.isNull():
                                continue
                            if tile.width() != tile_size or tile.height() != tile_size:
                                tile = tile.scaled(tile_size, tile_size, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)

                            dx = int(round(tx * tile_size - x_min))
                            dy = int(round(ty * tile_size - y_min))
                            painter.drawImage(dx, dy, tile)
                finally:
                    painter.end()

                if show_north or show_scale:
                    img = self._draw_os_overlays(
                        img,
                        zoom=zoom,
                        center_lat=center_lat,
                        show_north=bool(show_north),
                        show_scale=bool(show_scale),
                        tile_size=tile_size,
                    )

                if with_margin:
                    samples = self._build_detailed_samples(x_min, y_min, x_max, y_max, out_w, out_h, zoom, tile_size)
                    if samples:
                        img = self._add_bng_margin(img, samples, dashed_grid=bool(dashed_grid))

                QTimer.singleShot(0, lambda: self._finalise_detailed_tiles(img, to_clipboard, with_margin))
            except Exception as e:
                QTimer.singleShot(0, lambda: self._fail_detailed_tiles(str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def _fail_detailed_tiles(self, msg: str):
        self._detailed_tiles_busy = False
        self.toast("Export failed", "error")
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
            if self.statusBar().isVisible():
                self.statusBar().showMessage("Copied detailed export to clipboard", 6000)
            return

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
            return
        if not filename.lower().endswith(".png"):
            filename += ".png"

        if img.save(str(filename), "PNG"):
            self.toast("Saved image", "success")
            if self.statusBar().isVisible():
                self.statusBar().showMessage(f"Saved: {filename}", 8000)
        else:
            self.toast("Export failed", "error")
            print("[Detailed tiles] Failed to save PNG.")

    def _format_eta(self, seconds: float | None) -> str:
        if seconds is None:
            return ""
        s = int(max(0, round(float(seconds))))
        m, s = divmod(s, 60)
        h, m = divmod(m, 60)
        if h > 0:
            return f"{h:d}:{m:02d}:{s:02d}"
        return f"{m:d}:{s:02d}"

    @staticmethod
    def _meta_cache_key(meta: dict, include_model_fields: bool = False) -> str:
        bounds = dict(meta.get("bounds") or {})
        min_lng = float(bounds.get("minLng"))
        max_lng = float(bounds.get("maxLng"))
        min_lat = float(bounds.get("minLat"))
        max_lat = float(bounds.get("maxLat"))
        if min_lng > max_lng:
            min_lng, max_lng = max_lng, min_lng
        if min_lat > max_lat:
            min_lat, max_lat = max_lat, min_lat

        payload = {
            "captureMode": str(meta.get("captureMode") or "").strip().lower(),
            "captureProfile": str(meta.get("captureProfile") or "").strip().lower(),
            "fallbackCaptureMode": str(meta.get("fallbackCaptureMode") or "").strip().lower(),
            "format": str(meta.get("format") or "").strip().lower(),
            "includePropertyBoundaries": bool(meta.get("includePropertyBoundaries")),
            "bounds": {
                "minLng": round(min_lng, 7),
                "maxLng": round(max_lng, 7),
                "minLat": round(min_lat, 7),
                "maxLat": round(max_lat, 7),
            },
            "centerLng": round(float(meta.get("centerLng") or ((min_lng + max_lng) * 0.5)), 7),
            "centerLat": round(float(meta.get("centerLat") or ((min_lat + max_lat) * 0.5)), 7),
            "zoomTransport": int(meta.get("zoomTransport") or 0),
            "zoomBuildings": int(meta.get("zoomBuildings") or 0),
            "maxTransportTiles": int(meta.get("maxTransportTiles") or 0),
            "maxBuildingTiles": int(meta.get("maxBuildingTiles") or 0),
            "allowAdaptiveZoom": bool(meta.get("allowAdaptiveZoom", True)),
            "ngdPageLimit": int(meta.get("ngdPageLimit") or 0),
            "ngdMaxPages": int(meta.get("ngdMaxPages") or 0),
            "ngdRequestTimeoutS": float(meta.get("ngdRequestTimeoutS") or 0.0),
            "apiKey": str(meta.get("osApiKey") or ""),
        }
        if include_model_fields:
            payload["defaultFloorHeight"] = float(meta.get("defaultFloorHeight") or 3.0)
            payload["clipPadM"] = float(meta.get("clipPadM") or 1.25)
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    def _get_cached_capture(self, key: str) -> dict | None:
        now = time.monotonic()
        with self._capture3d_cache_lock:
            cached = self._capture3d_cache.get(key)
            if not cached:
                return None
            if (now - float(cached.get("ts") or 0.0)) > float(self._capture3d_cache_ttl_s):
                self._capture3d_cache.pop(key, None)
                return None
            return cached.get("data")

    def _put_cached_capture(self, key: str, data: dict) -> None:
        with self._capture3d_cache_lock:
            self._capture3d_cache[key] = {
                "ts": time.monotonic(),
                "data": data,
            }

    def _get_cached_model_data(self, key: str):
        now = time.monotonic()
        with self._model3d_cache_lock:
            cached = self._model3d_cache.get(key)
            if not cached:
                return None
            if (now - float(cached.get("ts") or 0.0)) > float(self._model3d_cache_ttl_s):
                self._model3d_cache.pop(key, None)
                return None
            return cached.get("data")

    def _put_cached_model_data(self, key: str, data) -> None:
        with self._model3d_cache_lock:
            self._model3d_cache[key] = {
                "ts": time.monotonic(),
                "data": data,
            }

    @staticmethod
    def _apply_captured_features(meta: dict, captured: dict) -> None:
        meta["roads"] = captured.get("roads") or []
        meta["railways"] = captured.get("railways") or []
        meta["buildings"] = captured.get("buildings") or []
        meta["propertyBoundaries"] = captured.get("propertyBoundaries") or []

    def _capture_features_for_3d(self, meta: dict, progress_cb=None, should_cancel=None) -> dict:
        capture_mode = str(meta.get("captureMode") or "").strip().lower()
        fallback_mode = str(meta.get("fallbackCaptureMode") or "vector_tile_decode").strip().lower()
        cache_key = ""
        if capture_mode in ("vector_tile_decode", "ngd_features"):
            try:
                cache_key = self._meta_cache_key(meta, include_model_fields=False)
            except Exception:
                cache_key = ""
        if cache_key:
            cached = self._get_cached_capture(cache_key)
            if isinstance(cached, dict):
                print("[3D export] Reusing cached capture payload.")
                return cached

        def _capture_vector_tiles() -> dict:
            captured_vts = capture_os_features_for_export(
                meta,
                progress_cb=progress_cb,
                should_cancel=should_cancel,
            )
            stats = captured_vts.get("stats") or {}
            print(
                "[3D export] Vector tile decode: "
                f"z_transport={stats.get('zoom_transport')}, "
                f"z_buildings={stats.get('zoom_buildings')}, "
                f"tiles_transport={stats.get('tiles_transport')}, "
                f"tiles_buildings={stats.get('tiles_buildings')}, "
                f"roads={stats.get('roads')}, railways={stats.get('railways')}, buildings={stats.get('buildings')}, "
                f"property_boundaries={stats.get('property_boundaries')}"
            )
            return captured_vts

        if capture_mode == "ngd_features":
            try:
                captured_ngd = capture_ngd_features_for_export(
                    meta,
                    progress_cb=progress_cb,
                    should_cancel=should_cancel,
                )
                stats = captured_ngd.get("stats") or {}
                print(
                    "[3D export] NGD features capture: "
                    f"profile={stats.get('profile')}, "
                    f"roads={stats.get('roads')}, railways={stats.get('railways')}, buildings={stats.get('buildings')}, "
                    f"property_boundaries={stats.get('property_boundaries')}, collections={stats.get('collections')}"
                )
                if cache_key:
                    self._put_cached_capture(cache_key, captured_ngd)
                return captured_ngd
            except Exception as e:
                if "cancelled" in str(e).lower():
                    raise
                if fallback_mode != "vector_tile_decode":
                    raise
                print(f"[3D export] NGD capture failed; falling back to vector tiles: {e}")
                captured_fb = _capture_vector_tiles()
                if cache_key:
                    self._put_cached_capture(cache_key, captured_fb)
                return captured_fb

        if capture_mode in ("", "vector_tile_decode"):
            captured_vts = _capture_vector_tiles()
            if cache_key:
                self._put_cached_capture(cache_key, captured_vts)
            return captured_vts

        if capture_mode in ("none", "manual"):
            return {
                "roads": meta.get("roads") or [],
                "railways": meta.get("railways") or [],
                "buildings": meta.get("buildings") or [],
                "propertyBoundaries": meta.get("propertyBoundaries") or [],
                "stats": {"source": "manual"},
            }

        raise ValueError(f"Unsupported capture mode: {capture_mode}")

    def _run_export_3d_worker(self, job: dict, meta: dict, fmt: str, ts: str):
        q: Queue = job["queue"]
        cancel_evt: threading.Event = job["cancel"]

        def emit_progress(label: str, pct: int, eta: float | None = None):
            q.put(("progress", str(label), int(max(0, min(100, pct))), eta))

        try:
            if cancel_evt.is_set():
                q.put(("cancelled",))
                return
            emit_progress("Preparing export...", 2, None)

            capture_mode = str(meta.get("captureMode") or "").strip().lower()
            if capture_mode:
                def _capture_progress(phase: str, done: int, total: int, eta: float | None = None):
                    if cancel_evt.is_set():
                        raise RuntimeError("cancelled")
                    pct = 4 + int((max(0, done) / max(1, total)) * 76)
                    emit_progress(f"{phase} {done}/{max(1, total)}", pct, eta)

                captured = self._capture_features_for_3d(
                    meta,
                    progress_cb=_capture_progress,
                    should_cancel=cancel_evt.is_set,
                )
                self._apply_captured_features(meta, captured)

            if cancel_evt.is_set():
                q.put(("cancelled",))
                return
            emit_progress("Preparing geometry...", 84, None)
            model_key = ""
            try:
                model_key = self._meta_cache_key(meta, include_model_fields=True)
            except Exception:
                model_key = ""
            data = self._get_cached_model_data(model_key) if model_key else None
            if data is not None:
                emit_progress("Using cached geometry...", 90, None)
            else:
                def _model_progress(phase: str, frac: float):
                    if cancel_evt.is_set():
                        raise RuntimeError("cancelled")
                    pct = 84 + int(max(0.0, min(1.0, float(frac))) * 8.0)
                    emit_progress(str(phase), pct, None)

                data = build_model_data(
                    meta,
                    progress_cb=_model_progress,
                    should_cancel=cancel_evt.is_set,
                )
                if model_key:
                    self._put_cached_model_data(model_key, data)

            roads_in = len(meta.get("roads") or [])
            bld_in = len(meta.get("buildings") or [])
            rail_in = len(meta.get("railways") or [])
            if (len(data.roads) + len(data.buildings) + len(data.railways)) == 0:
                q.put(("error", "[3D export] No geometry after model build. "
                                 f"input roads={roads_in}, buildings={bld_in}, railways={rail_in}; "
                                 f"output roads={len(data.roads)}, buildings={len(data.buildings)}, railways={len(data.railways)}"))
                return

            try:
                x0, y0, x1, y1 = data.bounds_xy
                tol = 1e-3
                total_pts = 0
                outside_pts = 0
                for coll in (data.roads, data.railways, data.buildings):
                    for feat in coll:
                        for x, y in feat.coords_xy:
                            total_pts += 1
                            if x < (x0 - tol) or x > (x1 + tol) or y < (y0 - tol) or y > (y1 + tol):
                                outside_pts += 1
                print(
                    f"[3D export] Boundary check: points={total_pts}, outside={outside_pts}, "
                    f"bounds=({x0:.3f},{y0:.3f})-({x1:.3f},{y1:.3f})"
                )
            except Exception as e:
                print(f"[3D export] Boundary check skipped: {e}")

            if cancel_evt.is_set():
                q.put(("cancelled",))
                return

            if fmt == "soundplan":
                emit_progress("Writing SoundPLAN package...", 94, None)
                package_dir = self._projects_dir() / "Exports" / ts
                summary = write_soundplan_package(package_dir, data)
                q.put(("soundplan", str(package_dir), summary))
                return

            emit_progress(f"Generating {fmt.upper()} payload...", 92, None)
            if fmt == "obj":
                ext = ".obj"
                title = "Save 3D Model (OBJ)"
                filt = "Wavefront OBJ (*.obj)"
                payload = export_obj(data, should_cancel=cancel_evt.is_set)
            elif fmt == "dxf":
                ext = ".dxf"
                title = "Save 3D Model (DXF)"
                filt = "AutoCAD DXF (*.dxf)"
                payload = export_dxf_3d(data, should_cancel=cancel_evt.is_set)
            else:
                ext = ".dae"
                title = "Save 3D Model (DAE)"
                filt = "Collada Model (*.dae)"
                payload = export_dae(data, should_cancel=cancel_evt.is_set)
            q.put((
                "payload",
                fmt,
                ext,
                title,
                filt,
                payload,
                int(data.utm_epsg),
                len(data.buildings),
                len(data.roads),
                len(data.railways),
                ts,
            ))
        except Exception as e:
            if "cancelled" in str(e).lower():
                q.put(("cancelled",))
            else:
                q.put(("error", str(e)))

    def _finish_export_3d_job(self, job: dict, outcome: tuple):
        try:
            job["timer"].stop()
        except Exception:
            pass
        try:
            job["dialog"].hide()
            job["dialog"].deleteLater()
        except Exception:
            pass
        self._export3d_job = None

        kind = outcome[0] if outcome else "error"
        try:
            self.view.page().runJavaScript("if(window.__atlas3dExportDone) __atlas3dExportDone();")
        except Exception:
            pass
        if kind == "cancelled":
            self.toast("3D export cancelled", "info", 2200)
            if self.statusBar().isVisible():
                self.statusBar().showMessage("3D export cancelled", 4000)
            return
        if kind == "error":
            msg = outcome[1] if len(outcome) > 1 else "Unknown error"
            self.toast("3D export failed", "error")
            print(f"[3D export] {msg}")
            return
        if kind == "soundplan":
            package_dir = pathlib.Path(outcome[1])
            summary = outcome[2] if len(outcome) > 2 else {}
            print(
                f"[3D export] SoundPLAN package ready: "
                f"buildings={summary.get('buildings', 0)}, roads={summary.get('roads', 0)}, "
                f"railways={summary.get('railways', 0)}, crs={summary.get('crs')}"
            )
            self.toast("Saved SoundPLAN package", "success")
            if self.statusBar().isVisible():
                self.statusBar().showMessage(
                    f"Saved SoundPLAN package: {package_dir} ({summary.get('buildings', 0)} buildings, "
                    f"{summary.get('roads', 0)} roads, {summary.get('railways', 0)} railways, {summary.get('crs')})",
                    10000,
                )
            try:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(package_dir)))
            except Exception:
                pass
            return
        if kind == "payload":
            _k, fmt, ext, title, filt, payload, utm_epsg, b_cnt, r_cnt, rail_cnt, ts = outcome
            out_dir = self._exports_dir()
            default_path = str(out_dir / f"atlaspro_3d_{ts}{ext}")
            filename, _ = QFileDialog.getSaveFileName(self, title, default_path, filt)
            if not filename:
                return
            if not filename.lower().endswith(ext):
                filename += ext
            try:
                pathlib.Path(filename).write_text(payload, encoding="utf-8")
            except Exception as e:
                self.toast("3D export failed", "error")
                print(f"[3D export] Failed to save output: {e}")
                return
            print(
                f"[3D export] Prepared {str(fmt).upper()} payload: "
                f"buildings={b_cnt}, roads={r_cnt}, railways={rail_cnt}, crs=EPSG:{utm_epsg}"
            )
            self.toast("Saved 3D model", "success")
            if self.statusBar().isVisible():
                self.statusBar().showMessage(
                    f"Saved 3D model: {pathlib.Path(filename).name} "
                    f"(CRS EPSG:{utm_epsg}, {b_cnt} buildings, {r_cnt} roads, {rail_cnt} railways)",
                    10000,
                )
            try:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(pathlib.Path(filename).parent)))
            except Exception:
                pass

    def _poll_export_3d_job(self):
        job = self._export3d_job
        if not job:
            return
        q: Queue = job["queue"]
        outcome = None
        while True:
            try:
                msg = q.get_nowait()
            except Empty:
                break
            kind = msg[0] if msg else ""
            if kind == "progress":
                _, label, pct, eta = msg
                eta_txt = self._format_eta(eta)
                if eta_txt:
                    label = f"{label}\nETA {eta_txt}"
                job["dialog"].setLabelText(str(label))
                job["dialog"].setValue(int(pct))
                if self.statusBar().isVisible():
                    self.statusBar().showMessage(f"3D export: {str(label).splitlines()[0]}", 1200)
            elif kind in ("error", "cancelled", "soundplan", "payload"):
                outcome = msg

        if outcome is not None:
            self._finish_export_3d_job(job, outcome)
            return

        th: threading.Thread = job["thread"]
        if not th.is_alive():
            if job["cancel"].is_set():
                self._finish_export_3d_job(job, ("cancelled",))
            else:
                self._finish_export_3d_job(job, ("error", "Export terminated unexpectedly."))

    def export_3d_model(self, meta_json: str):
        if self._export3d_job is not None:
            self.toast("3D export already running", "info", 1800)
            return
        if self._preview3d_job is not None:
            try:
                self._preview3d_job["cancel"].set()
            except Exception:
                pass
            try:
                self._preview3d_job["timer"].stop()
            except Exception:
                pass
            self._preview3d_job = None
        try:
            meta = json.loads(meta_json) if isinstance(meta_json, str) else (meta_json or {})
        except Exception:
            meta = {}
        if not meta.get("ok"):
            self.toast("3D export failed", "error")
            print("[3D export] Invalid request payload.")
            return

        fmt = str(meta.get("format") or "dae").strip().lower()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")

        dlg = ExportProgressDialog(self)
        dlg.setLabelText("Preparing export...")
        dlg.setValue(1)
        dlg.setCancelButtonText("Force Stop")
        dlg.show()

        cancel_evt = threading.Event()
        dlg.cancelled.connect(cancel_evt.set)

        q: Queue = Queue()
        job = {
            "dialog": dlg,
            "cancel": cancel_evt,
            "queue": q,
            "thread": None,
            "timer": QTimer(self),
        }
        timer: QTimer = job["timer"]
        timer.setInterval(120)
        timer.timeout.connect(self._poll_export_3d_job)

        th = threading.Thread(target=self._run_export_3d_worker, args=(job, meta, fmt, ts), daemon=True)
        job["thread"] = th
        self._export3d_job = job
        th.start()
        timer.start()

    def _run_preview_3d_worker(self, job: dict, meta: dict, fmt: str, request_id: int):
        q: Queue = job["queue"]
        cancel_evt: threading.Event = job["cancel"]

        def emit_progress(label: str, pct: int):
            q.put(("progress", int(request_id), str(label), int(max(0, min(100, pct)))))

        try:
            if cancel_evt.is_set():
                q.put(("cancelled", int(request_id)))
                return
            emit_progress("Preparing preview...", 2)

            capture_mode = str(meta.get("captureMode") or "").strip().lower()
            if capture_mode:
                def _capture_progress(phase: str, done: int, total: int, _eta: float | None = None):
                    if cancel_evt.is_set():
                        raise RuntimeError("cancelled")
                    pct = 4 + int((max(0, done) / max(1, total)) * 78)
                    emit_progress(f"{phase} {done}/{max(1, total)}", pct)

                captured = self._capture_features_for_3d(
                    meta,
                    progress_cb=_capture_progress,
                    should_cancel=cancel_evt.is_set,
                )
                self._apply_captured_features(meta, captured)

            if cancel_evt.is_set():
                q.put(("cancelled", int(request_id)))
                return
            emit_progress("Preparing preview scene...", 88)
            model_key = ""
            try:
                model_key = self._meta_cache_key(meta, include_model_fields=True)
            except Exception:
                model_key = ""
            data = self._get_cached_model_data(model_key) if model_key else None
            if data is None:
                def _model_progress(phase: str, frac: float):
                    if cancel_evt.is_set():
                        raise RuntimeError("cancelled")
                    pct = 88 + int(max(0.0, min(1.0, float(frac))) * 10.0)
                    emit_progress(str(phase), pct)

                data = build_model_data(
                    meta,
                    progress_cb=_model_progress,
                    should_cancel=cancel_evt.is_set,
                )
                if model_key:
                    self._put_cached_model_data(model_key, data)
            else:
                emit_progress("Using cached geometry...", 96)
            scene_payload = build_preview_scene(data, fmt=fmt, should_cancel=cancel_evt.is_set)
            scene_payload["requestId"] = int(request_id)
            scene_payload["format"] = str(fmt)
            scene_payload["utm_epsg"] = int(data.utm_epsg)
            q.put(("preview", int(request_id), scene_payload))
        except Exception as e:
            if "cancelled" in str(e).lower():
                q.put(("cancelled", int(request_id)))
            else:
                q.put(("error", int(request_id), str(e)))

    def _finish_preview_3d_job(self, job: dict, outcome: tuple):
        try:
            job["timer"].stop()
        except Exception:
            pass
        if self._preview3d_job is job:
            self._preview3d_job = None

        kind = outcome[0] if outcome else "error"
        req_id = int(outcome[1]) if len(outcome) > 1 else int(job.get("request_id") or 0)
        if kind == "preview":
            payload = outcome[2] if len(outcome) > 2 else {}
            try:
                js = (
                    "if(window.__atlas3dPreviewData)"
                    f" __atlas3dPreviewData({req_id}, {json.dumps(payload, separators=(',', ':'))});"
                )
                self.view.page().runJavaScript(js)
            except Exception:
                pass
            return
        if kind == "cancelled":
            try:
                self.view.page().runJavaScript(f"if(window.__atlas3dPreviewError) __atlas3dPreviewError({req_id}, 'cancelled');")
            except Exception:
                pass
            return
        msg = outcome[2] if len(outcome) > 2 else (outcome[1] if len(outcome) > 1 else "preview_failed")
        print(f"[3D preview] {msg}")
        try:
            self.view.page().runJavaScript(
                "if(window.__atlas3dPreviewError)"
                f" __atlas3dPreviewError({req_id}, {json.dumps(str(msg))});"
            )
        except Exception:
            pass

    def _poll_preview_3d_job(self):
        job = self._preview3d_job
        if not job:
            return
        q: Queue = job["queue"]
        outcome = None
        while True:
            try:
                msg = q.get_nowait()
            except Empty:
                break
            kind = msg[0] if msg else ""
            if kind == "progress":
                _, req_id, label, pct = msg
                try:
                    self.view.page().runJavaScript(
                        "if(window.__atlas3dPreviewProgress)"
                        f" __atlas3dPreviewProgress({int(req_id)}, {json.dumps(str(label))}, {int(pct)});"
                    )
                except Exception:
                    pass
            elif kind in ("error", "cancelled", "preview"):
                outcome = msg

        if outcome is not None:
            self._finish_preview_3d_job(job, outcome)
            return

        th: threading.Thread = job["thread"]
        if not th.is_alive():
            req_id = int(job.get("request_id") or 0)
            if job["cancel"].is_set():
                self._finish_preview_3d_job(job, ("cancelled", req_id))
            else:
                self._finish_preview_3d_job(job, ("error", req_id, "Preview worker terminated unexpectedly."))

    def request_3d_preview(self, meta_json: str):
        try:
            meta = json.loads(meta_json) if isinstance(meta_json, str) else (meta_json or {})
        except Exception:
            meta = {}
        if not meta.get("ok"):
            print("[3D preview] Invalid request payload.")
            return

        fmt = str(meta.get("format") or "dae").strip().lower()
        req_id = int(meta.get("previewRequestId") or 0)
        if req_id <= 0:
            self._preview3d_seq += 1
            req_id = int(self._preview3d_seq)

        prev = self._preview3d_job
        if prev:
            try:
                prev["cancel"].set()
            except Exception:
                pass
            try:
                prev["timer"].stop()
            except Exception:
                pass

        cancel_evt = threading.Event()
        q: Queue = Queue()
        job = {
            "cancel": cancel_evt,
            "queue": q,
            "thread": None,
            "timer": QTimer(self),
            "request_id": int(req_id),
        }
        timer: QTimer = job["timer"]
        timer.setInterval(110)
        timer.timeout.connect(self._poll_preview_3d_job)

        th = threading.Thread(target=self._run_preview_3d_worker, args=(job, meta, fmt, int(req_id)), daemon=True)
        job["thread"] = th
        self._preview3d_job = job
        th.start()
        timer.start()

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
    _set_windows_app_id()
    app = QApplication(sys.argv)
    icon_path = app_path("assets", "icons", "atlaspro.ico")
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))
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
