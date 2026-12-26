"""Многослойная полоса прогресса с картой торрента, RAM-кэшем mpv, главами и Precise Seeking."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QLinearGradient, QMouseEvent, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QLabel, QSizePolicy, QWidget


def format_time(sec: float) -> str:
    if sec < 0 or sec != sec:
        sec = 0
    total = int(sec)
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


class TimelineWidget(QWidget):
    """Интерактивный таймлайн с поддержкой точной подводки (Precise Seeking)."""

    seekPreview = Signal(float)   # перетаскивание
    seekCommitted = Signal(float) # клик или отпускание мыши

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(24)
        self.setMaximumHeight(26)
        self.setMinimumWidth(80)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._duration: float = 0.0
        self._position: float = 0.0
        self._downloaded_ranges: list[list[float]] = []  # [[0..1, 0..1], ...]
        self._cache_ranges: list[tuple[float, float]] = [] # [(sec, sec), ...]
        self._chapters: list[dict[str, Any]] = []

        self._hovered: bool = False
        self._hover_ratio: float = 0.0
        self._dragging: bool = False
        self._drag_start_x: float = 0.0
        self._drag_start_pos: float = 0.0
        self._drag_current_pos: float = 0.0
        self._precise_mode: bool = False

        # Плавающий тултип (отдельное окно ToolTip над HUD)
        self._tooltip = QLabel(self, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint)
        self._tooltip.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._tooltip.setStyleSheet(
            "QLabel { background: rgba(12, 16, 26, 246); color: #eef2f7;"
            " border: 1px solid rgba(255,255,255,0.14); border-radius: 8px;"
            " padding: 5px 10px; font-size: 12px; font-weight: 600; }"
        )
        self._tooltip.hide()

    def set_duration(self, dur: float) -> None:
        self._duration = max(0.0, float(dur))
        self.update()

    def set_position(self, pos: float) -> None:
        if not self._dragging:
            self._position = max(0.0, float(pos))
            self.update()

    def set_downloaded_ranges(self, ranges: list[list[float]]) -> None:
        self._downloaded_ranges = ranges or []
        self.update()

    def set_cache_ranges(self, ranges: list[tuple[float, float]]) -> None:
        self._cache_ranges = ranges or []
        self.update()

    def set_chapters(self, chapters: list[dict[str, Any]]) -> None:
        self._chapters = chapters or []
        self.update()

    def _chapter_at(self, time_sec: float) -> dict[str, Any] | None:
        for ch in self._chapters:
            if ch["start"] <= time_sec < ch["end"]:
                return ch
        if self._chapters and time_sec >= self._chapters[-1]["start"]:
            return self._chapters[-1]
        return None

    def _track_rect(self) -> QRectF:
        h = 7.5 if (self._hovered or self._dragging) else 5.0
        y = (self.height() - h) / 2.0
        return QRectF(8.0, y, max(1.0, self.width() - 16.0), h)

    def _ratio_from_x(self, x: float) -> float:
        r = self._track_rect()
        return max(0.0, min(1.0, (x - r.left()) / r.width()))

    def _update_tooltip(self, global_x: int, time_sec: float) -> None:
        ch = self._chapter_at(time_sec)
        time_str = format_time(time_sec)
        if ch and self._precise_mode:
            text = f"{ch['title']}  •  {time_str}  (точная подводка)"
        elif ch:
            text = f"{ch['title']}  •  {time_str}"
        elif self._precise_mode:
            text = f"{time_str}  (точная подводка)"
        else:
            text = time_str
        self._tooltip.setText(text)
        self._tooltip.adjustSize()
        top_left = self.mapToGlobal(QPoint(0, 0))
        win_right = top_left.x() + self.width()
        min_x = top_left.x()
        max_x = max(min_x, win_right - self._tooltip.width())
        screen = QGuiApplication.screenAt(QPoint(global_x, top_left.y()))
        if screen is not None:
            avail = screen.availableGeometry()
            min_x = max(min_x, avail.left() + 4)
            max_x = min(max_x, avail.right() - self._tooltip.width() - 4)
        tx = int(max(min_x, min(max_x, global_x - self._tooltip.width() / 2)))
        ty = int(top_left.y() - self._tooltip.height() - 8)
        self._tooltip.move(tx, ty)
        self._tooltip.show()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        tr = self._track_rect()
        radius = tr.height() / 2.0
        clip = QPainterPath()
        clip.addRoundedRect(tr, radius, radius)

        # Базовый трек
        painter.fillPath(clip, QColor(255, 255, 255, 36))

        painter.save()
        painter.setClipPath(clip)

        # Слой 1: загруженные куски торрента (мягкий голубой)
        dl_color = QColor(56, 189, 248, 88)
        for pair in self._downloaded_ranges:
            if len(pair) != 2:
                continue
            s = max(0.0, min(1.0, float(pair[0])))
            e = max(s, min(1.0, float(pair[1])))
            x = tr.left() + s * tr.width()
            w = max(2.0, (e - s) * tr.width())
            painter.fillRect(QRectF(x, tr.top(), w, tr.height()), dl_color)

        # Слой 2: RAM-кэш mpv
        if self._duration > 0 and self._cache_ranges:
            buf_color = QColor(255, 255, 255, 68)
            for s_sec, e_sec in self._cache_ranges:
                s = max(0.0, min(1.0, s_sec / self._duration))
                e = max(s, min(1.0, e_sec / self._duration))
                x = tr.left() + s * tr.width()
                w = max(2.0, (e - s) * tr.width())
                painter.fillRect(QRectF(x, tr.top(), w, tr.height()), buf_color)

        # Слой 3: текущая позиция (градиент)
        shown_pos = self._drag_current_pos if self._dragging else self._position
        ratio = (shown_pos / self._duration) if self._duration > 0 else 0.0
        ratio = max(0.0, min(1.0, ratio))
        if ratio > 0:
            played_w = ratio * tr.width()
            grad = QLinearGradient(tr.left(), tr.top(), tr.left() + played_w, tr.top())
            grad.setColorAt(0.0, QColor(14, 165, 233, 255))
            grad.setColorAt(1.0, QColor(56, 189, 248, 255))
            painter.fillRect(QRectF(tr.left(), tr.top(), played_w, tr.height()), grad)

        # Индикатор позиции курсора при наведении
        if self._hovered and not self._dragging and self._duration > 0:
            hx = tr.left() + self._hover_ratio * tr.width()
            painter.setPen(QPen(QColor(255, 255, 255, 130), 1.5))
            painter.drawLine(QPointF(hx, tr.top()), QPointF(hx, tr.bottom()))

        # Слой 4: засечки глав
        if self._duration > 0 and len(self._chapters) > 1:
            pen = QPen(QColor(0, 0, 0, 220), 2.0)
            painter.setPen(pen)
            for ch in self._chapters[1:]:
                cs = float(ch.get("start", 0.0))
                if 0 < cs < self._duration:
                    cx = tr.left() + (cs / self._duration) * tr.width()
                    painter.drawLine(QPointF(cx, tr.top()), QPointF(cx, tr.bottom()))

        painter.restore()

        # Ползунок с мягким свечением при наведении/перетаскивании
        if self._duration > 0:
            thumb_x = tr.left() + ratio * tr.width()
            thumb_center = QPointF(thumb_x, tr.center().y())
            if self._hovered or self._dragging:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(56, 189, 248, 80))
                painter.drawEllipse(thumb_center, 11.0, 11.0)
                thumb_r = 6.5
            else:
                thumb_r = 4.5
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255))
            painter.drawEllipse(thumb_center, thumb_r, thumb_r)

    def enterEvent(self, _event) -> None:
        self._hovered = True
        self.update()

    def leaveEvent(self, _event) -> None:
        self._hovered = False
        if not self._dragging:
            self._tooltip.hide()
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._duration > 0:
            self._dragging = True
            self._drag_start_x = event.position().x()
            ratio = self._ratio_from_x(event.position().x())
            self._drag_start_pos = ratio * self._duration
            self._drag_current_pos = self._drag_start_pos
            self._precise_mode = False
            self.seekPreview.emit(self._drag_current_pos)
            self._update_tooltip(int(event.globalPosition().x()), self._drag_current_pos)
            self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        ratio = self._ratio_from_x(event.position().x())
        if self._dragging and self._duration > 0:
            # Precise Seeking: при уводе мыши вверх над полосой уменьшаем чувствительность
            dy = -event.position().y()
            if dy > 25:
                factor = max(0.15, 1.0 - (dy - 25.0) / 180.0)
                self._precise_mode = True
            else:
                factor = 1.0
                self._precise_mode = False
            dx_px = event.position().x() - self._drag_start_x
            tr_w = max(1.0, self._track_rect().width())
            delta_sec = (dx_px / tr_w) * self._duration * factor
            self._drag_current_pos = max(0.0, min(self._duration, self._drag_start_pos + delta_sec))
            self.seekPreview.emit(self._drag_current_pos)
            self._update_tooltip(int(event.globalPosition().x()), self._drag_current_pos)
            self.update()
        elif self._duration > 0:
            self._hover_ratio = ratio
            self._precise_mode = False
            self._update_tooltip(int(event.globalPosition().x()), ratio * self._duration)
            self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            self._precise_mode = False
            target = self._drag_current_pos
            self._position = target
            self._tooltip.hide()
            self.seekCommitted.emit(target)
            self.update()
