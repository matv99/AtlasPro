from __future__ import annotations

import datetime
import math
import pathlib
import time
from typing import Callable, Optional

from PySide6.QtCore import QEasingCurve, QElapsedTimer, QPropertyAnimation, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QGuiApplication, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QRadialGradient
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication, QGraphicsOpacityEffect, QLabel, QProgressBar, QWidget


PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
ASSET_ROOT = PROJECT_ROOT / "assets" / "splash"
MARK_ASSET = ASSET_ROOT / "atlas_mark.svg"

BRAND_BLUE = QColor("#0f2ef2")
PANEL_WHITE = QColor("#ffffff")
PANEL_SOFT_BLUE = QColor("#f4f8ff")


def _blue(alpha: int) -> QColor:
    c = QColor(BRAND_BLUE)
    c.setAlpha(max(0, min(255, int(alpha))))
    return c


class AtlasProgressBar(QProgressBar):
    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setRange(0, 100)
        self.setValue(0)
        self.setTextVisible(False)
        self.setFixedHeight(5)
        self.setStyleSheet(
            """
            QProgressBar {
                background: rgba(15, 46, 242, 0.14);
                border: 0px;
                border-radius: 2px;
            }
            QProgressBar::chunk {
                background: #0f2ef2;
                border-radius: 2px;
            }
            """
        )
        self._target = 0
        self._indeterminate = False
        self._value_anim = QPropertyAnimation(self, b"value", self)
        self._value_anim.setDuration(320)
        self._value_anim.setEasingCurve(QEasingCurve.OutCubic)

    def set_progress(self, value: Optional[float]) -> None:
        if value is None:
            if not self._indeterminate:
                self._indeterminate = True
                self._value_anim.stop()
                self.setRange(0, 0)
            return

        pct = max(0, min(100, int(round(float(value)))))
        pct = max(pct, self._target)

        if self._indeterminate:
            self._indeterminate = False
            self.setRange(0, 100)
            self.setValue(self._target)

        if pct == self._target:
            return

        self._target = pct
        self._value_anim.stop()
        self._value_anim.setStartValue(self.value())
        self._value_anim.setEndValue(self._target)
        self._value_anim.start()


class AtlasProSplashScreen(QWidget):
    # Edit tagline here.
    TAGLINE = "Spatial Intelligence for Planning and Analysis"
    # Edit version label here.
    VERSION_LABEL = "v0.1.0"
    DEFAULT_STATUS = "Configuring main window..."
    MIN_VISIBLE_MS = 5000

    def __init__(self) -> None:
        flags = Qt.SplashScreen | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
        super().__init__(None, flags)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFixedSize(420, 260)

        self._closing = False
        self._shown_clock = QElapsedTimer()
        self._anim_started_at = time.monotonic()
        self._anim_phase = 0.0
        self._text_opacity = 0.0
        self._tagline = self.TAGLINE

        self._mark_renderer = QSvgRenderer(str(MARK_ASSET), self)
        if not self._mark_renderer.isValid():
            raise FileNotFoundError(f"Invalid splash SVG: {MARK_ASSET}")

        self.status_label = QLabel(self)
        self.status_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.status_label.setStyleSheet("color: rgba(15, 46, 242, 0.70); font-size: 11px;")
        self.status_label.setText(self.DEFAULT_STATUS)

        self.attribution_label = QLabel(self)
        self.attribution_label.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.attribution_label.setWordWrap(True)
        self.attribution_label.setStyleSheet(
            "color: rgba(15, 46, 242, 0.68); font-size: 8px; "
            "background: rgba(255, 255, 255, 214); "
            "border: 1px solid rgba(15, 46, 242, 0.20); "
            "border-radius: 6px; padding: 2px 6px;"
        )
        self.attribution_label.setText(self._attribution_text())

        self.progress = AtlasProgressBar(self)

        self._status_opacity = QGraphicsOpacityEffect(self.status_label)
        self.status_label.setGraphicsEffect(self._status_opacity)
        self._status_opacity.setOpacity(0.0)

        self._attrib_opacity = QGraphicsOpacityEffect(self.attribution_label)
        self.attribution_label.setGraphicsEffect(self._attrib_opacity)
        self._attrib_opacity.setOpacity(0.0)

        self._progress_opacity = QGraphicsOpacityEffect(self.progress)
        self.progress.setGraphicsEffect(self._progress_opacity)
        self._progress_opacity.setOpacity(0.0)

        self._fade_animations: list[tuple[QPropertyAnimation, int]] = []
        self._register_fade(self._status_opacity, duration_ms=700, delay_ms=120)
        self._register_fade(self._progress_opacity, duration_ms=780, delay_ms=220)
        self._register_fade(self._attrib_opacity, duration_ms=900, delay_ms=420)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(33)
        self._anim_timer.timeout.connect(self._tick_animation)

        self._exit_anim: Optional[QPropertyAnimation] = None

    # Edit attribution text here.
    def _attribution_text(self) -> str:
        year = datetime.date.today().year
        return (
            "Attributions: Google Maps, "
            f"OS data © Crown copyright and database right {year}, "
            "OpenStreetMap contributors (ODbL), "
            "Qt / PySide6"
        )

    def _mark_pixmap(self, size: int = 64) -> QPixmap:
        dpr = self.devicePixelRatioF() if self.devicePixelRatioF() > 0 else 1.0
        logical_size = max(16, int(round(size)))
        px = max(1, int(round(logical_size * dpr)))
        pix = QPixmap(px, px)
        pix.setDevicePixelRatio(dpr)
        pix.fill(Qt.transparent)

        painter = QPainter(pix)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

        # Fit the SVG viewBox into a padded square target to prevent clipping.
        view = self._mark_renderer.viewBoxF()
        if (not view.isValid()) or view.width() <= 0.0 or view.height() <= 0.0:
            view = QRectF(0.0, 0.0, float(logical_size), float(logical_size))

        inset = float(logical_size) * 0.055
        avail = QRectF(
            inset,
            inset,
            max(1.0, float(logical_size) - (2.0 * inset)),
            max(1.0, float(logical_size) - (2.0 * inset)),
        )
        scale = min(avail.width() / view.width(), avail.height() / view.height())
        target_w = view.width() * scale
        target_h = view.height() * scale
        target = QRectF(
            avail.center().x() - (target_w * 0.5),
            avail.center().y() - (target_h * 0.5),
            target_w,
            target_h,
        )

        self._mark_renderer.render(painter, target)
        painter.end()
        return pix

    def center_on_primary(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if not screen:
            return
        geo = screen.availableGeometry()
        x = geo.x() + (geo.width() - self.width()) // 2
        y = geo.y() + (geo.height() - self.height()) // 2
        self.move(x, y)

    def set_status(self, text: str) -> None:
        msg = (text or "").strip() or self.DEFAULT_STATUS
        self.status_label.setText(msg)

    def set_tagline(self, text: str) -> None:
        self._tagline = (text or "").strip() or self.TAGLINE
        self.update()

    def set_progress(self, value: Optional[float]) -> None:
        self.progress.set_progress(value)

    def finish(self, on_closed: Optional[Callable[[], None]] = None) -> None:
        if self._closing:
            return
        self._closing = True
        remaining = max(0, self.MIN_VISIBLE_MS - self._shown_clock.elapsed())
        QTimer.singleShot(remaining, lambda: self._start_exit(on_closed))

    def _start_exit(self, on_closed: Optional[Callable[[], None]] = None) -> None:
        self._exit_anim = QPropertyAnimation(self, b"windowOpacity", self)
        self._exit_anim.setDuration(190)
        self._exit_anim.setStartValue(1.0)
        self._exit_anim.setEndValue(0.0)
        self._exit_anim.setEasingCurve(QEasingCurve.InCubic)

        def _done() -> None:
            self.close()
            if on_closed:
                on_closed()

        self._exit_anim.finished.connect(_done)
        self._exit_anim.start()

    def _register_fade(self, effect: QGraphicsOpacityEffect, duration_ms: int, delay_ms: int) -> None:
        anim = QPropertyAnimation(effect, b"opacity", self)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setDuration(max(120, int(duration_ms)))
        anim.setEasingCurve(QEasingCurve.OutCubic)
        self._fade_animations.append((anim, max(0, int(delay_ms))))

    def _start_fades(self) -> None:
        for anim, delay in self._fade_animations:
            anim.stop()
            if delay <= 0:
                anim.start()
            else:
                QTimer.singleShot(delay, anim.start)

    def _tick_animation(self) -> None:
        elapsed = max(0.0, time.monotonic() - self._anim_started_at)
        self._anim_phase = elapsed * 1.8
        self._text_opacity = min(1.0, elapsed / 1.1)
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.setWindowOpacity(1.0)
        self._shown_clock.restart()
        self._anim_started_at = time.monotonic()
        self._anim_phase = 0.0
        self._text_opacity = 0.0
        self._status_opacity.setOpacity(0.0)
        self._attrib_opacity.setOpacity(0.0)
        self._progress_opacity.setOpacity(0.0)
        self._start_fades()
        if not self._anim_timer.isActive():
            self._anim_timer.start()

    def closeEvent(self, event) -> None:
        self._anim_timer.stop()
        super().closeEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        left = 34
        right = 34
        bar_bottom = 28
        status_gap = 8
        attr_h = 34
        status_h = 16
        bar_h = int(self.progress.height())
        bar_y = self.height() - bar_bottom - bar_h
        status_y = bar_y - status_gap - status_h
        attr_y = status_y - attr_h - 14

        width = self.width() - left - right
        self.progress.setGeometry(left, bar_y, width, bar_h)
        self.status_label.setGeometry(left, status_y, width, status_h)
        self.attribution_label.setGeometry(left, attr_y, width - 60, attr_h)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        panel = self.rect().adjusted(6, 6, -6, -6)

        for i in range(4):
            alpha = max(0, 36 - (i * 9))
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(9, 17, 46, alpha))
            painter.drawRoundedRect(panel.adjusted(-i, -i + 1, i, i + 1), 18 + i, 18 + i)

        self._paint_panel(painter, panel, self._anim_phase, self._text_opacity)

    def _paint_panel(self, painter: QPainter, rect: QRect, phase: float, text_opacity: float) -> None:
        w = rect.width()
        h = rect.height()
        drift_x = math.sin(phase * 0.45) * (w * 0.028)
        drift_y = math.cos(phase * 0.65) * (h * 0.018)
        crest_sway = math.sin(phase * 1.15) * (h * 0.012)
        crest2_sway = math.cos(phase * 0.95 + 0.8) * (h * 0.010)

        clip_path = QPainterPath()
        clip_path.addRoundedRect(rect, 18, 18)
        painter.save()
        painter.setClipPath(clip_path)

        bg = QLinearGradient(
            rect.left() - drift_x * 0.7,
            rect.top() + drift_y * 0.5,
            rect.right() + drift_x,
            rect.bottom() - drift_y * 0.4,
        )
        bg.setColorAt(0.0, PANEL_WHITE)
        bg.setColorAt(0.55, PANEL_WHITE)
        bg.setColorAt(1.0, PANEL_SOFT_BLUE)
        painter.setBrush(bg)
        painter.setPen(Qt.NoPen)
        painter.drawRect(rect)

        tint = QLinearGradient(rect.left(), rect.top(), rect.right(), rect.bottom())
        tint.setColorAt(0.0, _blue(8))
        tint.setColorAt(0.45, _blue(4))
        tint.setColorAt(1.0, _blue(14))
        painter.fillRect(rect, tint)

        aura = QRadialGradient(
            rect.right() - w * 0.08 + drift_x,
            rect.top() + h * 0.2 + drift_y,
            w * 0.6,
        )
        aura.setColorAt(0.0, _blue(36))
        aura.setColorAt(0.6, _blue(12))
        aura.setColorAt(1.0, _blue(0))
        painter.setBrush(aura)
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(rect.adjusted(8, 8, -8, -8), 16, 16)

        crest = QPainterPath()
        crest.moveTo(rect.left() - 0.12 * w, rect.top() + 0.68 * h + crest_sway)
        crest.cubicTo(
            rect.left() + 0.06 * w,
            rect.top() + 0.54 * h + crest_sway * 0.9,
            rect.left() + 0.33 * w,
            rect.top() + 0.86 * h - crest_sway * 0.8,
            rect.left() + 0.58 * w,
            rect.top() + 0.70 * h + crest_sway * 0.7,
        )
        crest.cubicTo(
            rect.left() + 0.72 * w,
            rect.top() + 0.56 * h + crest_sway * 0.8,
            rect.left() + 0.94 * w,
            rect.top() + 0.79 * h - crest_sway * 0.6,
            rect.right() + 0.16 * w,
            rect.top() + 0.66 * h + crest_sway,
        )

        wave_fill = QPainterPath(crest)
        wave_fill.lineTo(rect.right() + 0.12 * w, rect.bottom() + 0.1 * h)
        wave_fill.lineTo(rect.left() - 0.12 * w, rect.bottom() + 0.1 * h)
        wave_fill.closeSubpath()

        fill_grad = QLinearGradient(
            rect.left() - drift_x * 0.35,
            rect.top() + 0.7 * h + drift_y * 0.2,
            rect.right() + drift_x * 0.45,
            rect.bottom(),
        )
        fill_grad.setColorAt(0.0, _blue(30))
        fill_grad.setColorAt(0.5, _blue(14))
        fill_grad.setColorAt(1.0, _blue(38))
        painter.setBrush(fill_grad)
        painter.setPen(Qt.NoPen)
        painter.drawPath(wave_fill)

        wave_pen = QPen(_blue(102), 14)
        wave_pen.setCapStyle(Qt.RoundCap)
        wave_pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(wave_pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(crest)

        painter.setPen(QPen(QColor(255, 255, 255, 235), 6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.drawPath(crest)

        wave2 = QPainterPath()
        wave2.moveTo(rect.left() - 0.07 * w, rect.top() + 0.80 * h + crest2_sway)
        wave2.cubicTo(
            rect.left() + 0.16 * w,
            rect.top() + 0.70 * h + crest2_sway * 0.7,
            rect.left() + 0.44 * w,
            rect.top() + 0.96 * h - crest2_sway * 0.6,
            rect.left() + 0.67 * w,
            rect.top() + 0.76 * h + crest2_sway * 0.8,
        )
        wave2.cubicTo(
            rect.left() + 0.84 * w,
            rect.top() + 0.65 * h + crest2_sway * 0.7,
            rect.right() + 0.05 * w,
            rect.top() + 0.86 * h - crest2_sway * 0.6,
            rect.right() + 0.2 * w,
            rect.top() + 0.75 * h + crest2_sway,
        )
        painter.setPen(QPen(_blue(70), 3))
        painter.drawPath(wave2)

        ridge = QPainterPath()
        ridge.moveTo(rect.left() - 0.05 * w, rect.top() + 0.74 * h - crest_sway * 0.35)
        ridge.cubicTo(
            rect.left() + 0.18 * w,
            rect.top() + 0.64 * h + crest_sway * 0.25,
            rect.left() + 0.48 * w,
            rect.top() + 0.82 * h - crest_sway * 0.3,
            rect.left() + 0.78 * w,
            rect.top() + 0.70 * h + crest_sway * 0.3,
        )
        ridge.cubicTo(
            rect.left() + 0.88 * w,
            rect.top() + 0.66 * h + crest_sway * 0.2,
            rect.right() + 0.08 * w,
            rect.top() + 0.75 * h - crest_sway * 0.2,
            rect.right() + 0.16 * w,
            rect.top() + 0.71 * h + crest_sway * 0.2,
        )
        painter.setPen(QPen(_blue(48), 2))
        painter.drawPath(ridge)

        mesh_alpha = int(78 + 20 * (0.5 + 0.5 * math.sin(phase * 0.75)))
        painter.setPen(QPen(_blue(mesh_alpha), 1))
        for i in range(8):
            y = rect.bottom() - 22 - i * 7
            painter.drawLine(rect.left() + 36, y, rect.left() + 178, y - 18)

        painter.restore()

        painter.setBrush(Qt.NoBrush)
        painter.setPen(_blue(62))
        painter.drawRoundedRect(rect, 18, 18)

        logo = self._mark_pixmap(64)
        painter.save()
        painter.setOpacity(max(0.0, min(1.0, text_opacity + 0.08)))
        painter.drawPixmap(rect.left() + 36, rect.top() + 46, logo)
        painter.restore()

        atlas_font = QFont("Avenir Next", 20)
        atlas_font.setWeight(QFont.Medium)
        pro_font = QFont("Avenir Next", 20)
        pro_font.setWeight(QFont.Bold)

        x = rect.left() + 120
        y = rect.top() + 86

        painter.setPen(_blue(int(190 * text_opacity)))
        painter.setFont(atlas_font)
        atlas_text = "ATLAS"
        painter.drawText(x, y, atlas_text)

        atlas_w = painter.fontMetrics().horizontalAdvance(atlas_text)
        painter.setPen(_blue(int(255 * text_opacity)))
        painter.setFont(pro_font)
        painter.drawText(x + atlas_w + 8, y, "PRO")

        tagline_font = QFont("Avenir Next", 9)
        tagline_font.setWeight(QFont.Normal)
        painter.setFont(tagline_font)
        painter.setPen(_blue(int(128 * text_opacity)))
        painter.drawText(x, rect.top() + 112, self._tagline)

        version = self.VERSION_LABEL
        painter.setPen(_blue(int(120 * text_opacity)))
        version_font = QFont("Avenir Next", 9)
        version_font.setWeight(QFont.Medium)
        painter.setFont(version_font)
        text_w = painter.fontMetrics().horizontalAdvance(version)
        painter.drawText(rect.right() - text_w - 12, rect.bottom() - 12, version)


__all__ = ["AtlasProSplashScreen"]
