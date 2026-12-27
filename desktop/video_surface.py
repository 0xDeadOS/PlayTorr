"""Поверхность вывода видео mpv (--wid), пробрасывающая события мыши и клавиш в Lua-OSC."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import (
    QDragEnterEvent,
    QDropEvent,
    QKeyEvent,
    QMouseEvent,
    QWheelEvent,
)
from PySide6.QtWidgets import QWidget

if TYPE_CHECKING:
    from desktop.ui_main import MainWindow


class VideoSurface(QWidget):
    """Поверхность вывода видео mpv (--wid), пробрасывающая мышь и клавиши в Lua-OSC."""

    def __init__(self, main_window: MainWindow) -> None:
        super().__init__(main_window)
        self.main_window = main_window
        self._last_move_ts = 0.0
        self._left_down = False
        self.setStyleSheet("background: #000000;")
        self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow, True)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAcceptDrops(True)

    def _norm(self, pos) -> tuple[float, float]:
        w = max(1, self.width())
        h = max(1, self.height())
        nx = max(0.0, min(1.0, float(pos.x()) / w))
        ny = max(0.0, min(1.0, float(pos.y()) / h))
        return nx, ny

    def _osc_active(self) -> bool:
        return bool(self.main_window._native_osc and self.main_window._mode == "player")

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._osc_active():
            self.unsetCursor()
            now = time.monotonic()
            if self._left_down or (now - self._last_move_ts) >= 0.016:
                self._last_move_ts = now
                nx, ny = self._norm(event.position())
                self.main_window.mpv.send_osc_mouse("move", nx, ny)
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._osc_active():
            self.setFocus()
            self.unsetCursor()
            nx, ny = self._norm(event.position())
            if event.button() == Qt.MouseButton.LeftButton:
                self._left_down = True
                self.main_window.mpv.send_osc_mouse("down", nx, ny, "left")
            elif event.button() == Qt.MouseButton.RightButton:
                self.main_window.mpv.send_osc_mouse("down", nx, ny, "right")
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._osc_active():
            nx, ny = self._norm(event.position())
            if event.button() == Qt.MouseButton.LeftButton:
                self._left_down = False
                self.main_window.mpv.send_osc_mouse("up", nx, ny, "left")
            elif event.button() == Qt.MouseButton.RightButton:
                self.main_window.mpv.send_osc_mouse("up", nx, ny, "right")
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if self._osc_active() and event.button() == Qt.MouseButton.LeftButton:
            nx, ny = self._norm(event.position())
            self.main_window.mpv.send_osc_mouse("dbl", nx, ny, "left")
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if self._osc_active():
            nx, ny = self._norm(event.position())
            delta = "1" if event.angleDelta().y() > 0 else "-1"
            self.main_window.mpv.send_osc_mouse("wheel", nx, ny, delta)
            return
        super().wheelEvent(event)

    def leaveEvent(self, event) -> None:
        self._left_down = False
        self.unsetCursor()
        if self._osc_active():
            self.main_window.mpv.send_osc_mouse("leave", -1.0, -1.0)
        super().leaveEvent(event)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        self.main_window.dragEnterEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self.main_window.dropEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        self.main_window.keyPressEvent(event)

