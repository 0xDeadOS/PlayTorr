"""Общие UI-утилиты и виджеты стартового экрана PlayTorr."""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from PySide6.QtCore import QPoint, QSize, Qt
from PySide6.QtGui import QFontMetrics, QMouseEvent, QPainter
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from desktop.icons import svg_icon, svg_pixmap

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".webm", ".mov", ".m4v", ".ts", ".m2ts", ".wmv", ".flv"}
SUB_EXTS = {".srt", ".ass", ".ssa", ".vtt"}
AUDIO_EXTS = {".mka", ".ac3", ".eac3", ".dts", ".flac", ".aac", ".ogg", ".opus", ".mp3", ".wav"}
_EXTERNAL_AUDIO_DIR_HINTS = {
    "sound", "audio", "rus", "rus sound", "voices", "voice", "dub", "озвучка", "звук", "аудио",
}
_NATURAL_RE = re.compile(r"(\d+)")


def find_local_external_audio(video_path: Path) -> list[tuple[Path, str]]:
    """Ищет внешние аудиодорожки (.mka и др.) в папке видео и соседних подпапках (Sound/, Rus Sound/ и т. д.)."""
    from backend.torrent_manager import extract_episode_key

    if not video_path:
        return []
    parent = video_path.parent
    if not parent.is_dir():
        return []

    v_stem = video_path.stem.lower()
    v_key = extract_episode_key(v_stem)
    results: list[tuple[Path, str]] = []
    seen: set[str] = set()

    def _scan_dir(folder: Path, prefix: str = "") -> None:
        try:
            entries = sorted(folder.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for entry in entries:
            if not entry.is_file():
                continue
            if entry.suffix.lower() not in AUDIO_EXTS:
                continue
            a_stem = entry.stem.lower()
            matched = (
                a_stem == v_stem
                or a_stem.startswith(v_stem + ".")
                or a_stem.startswith(v_stem + "_")
                or a_stem.startswith(v_stem + "-")
                or a_stem.startswith(v_stem + " ")
            )
            if not matched and v_key is not None:
                a_key = extract_episode_key(a_stem)
                if a_key is not None:
                    v_s, v_e = v_key
                    a_s, a_e = a_key
                    if v_e == a_e and (v_s == a_s or v_s is None or a_s is None):
                        matched = True
            if matched:
                norm = os.path.normcase(str(entry.resolve()))
                if norm not in seen:
                    seen.add(norm)
                    label = f"{prefix} — {entry.stem}" if prefix else entry.stem
                    results.append((entry.resolve(), label))

    # 1. В той же папке, что и видео
    _scan_dir(parent)

    # 2. В подпапках (Sound/, Rus Sound/, Voices/ и до одного уровня вложенности внутри них)
    try:
        subdirs = [d for d in sorted(parent.iterdir(), key=lambda p: p.name.lower()) if d.is_dir()]
    except OSError:
        subdirs = []

    for sub in subdirs:
        sub_lower = sub.name.lower().strip()
        is_audio_dir = (sub_lower in _EXTERNAL_AUDIO_DIR_HINTS) or any(
            h in sub_lower for h in ("sound", "audio", "rus", "dub", "voice", "озвуч", "звук")
        )
        if not is_audio_dir:
            continue
        _scan_dir(sub, prefix=sub.name)
        try:
            for nested in sorted(sub.iterdir(), key=lambda p: p.name.lower()):
                if nested.is_dir():
                    _scan_dir(nested, prefix=f"{sub.name}/{nested.name}")
        except OSError:
            continue

    return results

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002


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


def format_bytes(num: int | float) -> str:
    if not num or num <= 0:
        return "0 Б"
    units = ["Б", "КБ", "МБ", "ГБ", "ТБ"]
    val = float(num)
    idx = 0
    while val >= 1024 and idx < len(units) - 1:
        val /= 1024
        idx += 1
    fmt = f"{val:.0f}" if (val >= 100 or idx == 0) else f"{val:.1f}"
    return f"{fmt} {units[idx]}"


def _path_size_bytes(path: Path) -> int:
    """Безопасно подсчитывает размер файла или каталога в байтах."""
    try:
        if not path.exists():
            return 0
        if path.is_file():
            return int(path.stat().st_size)
        if path.is_dir():
            total = 0
            for root, _dirs, files in os.walk(path):
                for fname in files:
                    try:
                        total += int((Path(root) / fname).stat().st_size)
                    except OSError:
                        pass
            return total
    except OSError:
        return 0
    return 0


def _natural_sort_key(text: str) -> list[Any]:
    return [int(p) if p.isdigit() else p for p in _NATURAL_RE.split(text.lower())]


def _set_prevent_sleep(prevent: bool) -> None:
    if os.name != "nt":
        return
    try:
        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED if prevent else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def _reveal_in_explorer(path: Path) -> None:
    if os.name != "nt":
        return
    try:
        resolved = path.resolve()
        if resolved.is_file():
            subprocess.Popen(["explorer", "/select,", str(resolved)])
        elif resolved.is_dir():
            subprocess.Popen(["explorer", str(resolved)])
    except Exception:
        pass


def _enable_windows_dark_titlebar(widget: QWidget) -> None:
    """Включает тёмную системную рамку окна (Windows 10/11 DWM)."""
    if os.name != "nt":
        return
    try:
        hwnd = int(widget.winId())
        value = ctypes.c_int(1)
        dwmapi = ctypes.windll.dwmapi
        res = dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(value), ctypes.sizeof(value))
        if res != 0:
            dwmapi.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(value), ctypes.sizeof(value))
    except Exception:
        pass


def _make_mouse_transparent(widget: QWidget) -> None:
    """Пропускает события мыши к родительскому виджету."""
    widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)


class ElidedLabel(QLabel):
    """Метка с автоматическим троеточием, не раздувающая минимальную ширину окна."""

    def __init__(
        self,
        text: str = "",
        elide_mode: Qt.TextElideMode = Qt.TextElideMode.ElideMiddle,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._full_text = text
        self._elide_mode = elide_mode
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setToolTip(text)

    def setText(self, text: str) -> None:
        self._full_text = text or ""
        self.setToolTip(self._full_text)
        self.update()

    def text(self) -> str:
        return self._full_text

    def sizeHint(self) -> QSize:
        fm = QFontMetrics(self.font())
        return QSize(min(180, fm.horizontalAdvance(self._full_text)), max(20, fm.height() + 4))

    def minimumSizeHint(self) -> QSize:
        return QSize(0, max(18, QFontMetrics(self.font()).height()))

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.setFont(self.font())
        fm = QFontMetrics(self.font())
        elided = fm.elidedText(self._full_text, self._elide_mode, max(0, self.width() - 4))
        painter.drawText(self.rect(), int(self.alignment() | Qt.AlignmentFlag.AlignVCenter), elided)


class HistoryItemWidget(QWidget):
    """Карточка недавнего просмотра на стартовом экране."""

    def __init__(
        self,
        kind: str,
        title: str,
        subtitle: str,
        progress_pct: int,
        is_completed: bool = False,
        tooltip_title: str = "",
        on_open=None,
        on_menu=None,
        on_select=None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setStyleSheet("background: transparent;")
        self._on_open = on_open
        self._on_menu = on_menu
        self._on_select = on_select
        self._pressed_left = False

        row = QHBoxLayout(self)
        row.setContentsMargins(12, 10, 12, 10)
        row.setSpacing(12)

        badge_icon_name = {
            "torrent_file": "file_torrent",
            "magnet": "magnet",
            "local": "folder_video",
        }.get(kind, "folder_video")
        kind_tooltip = {
            "torrent_file": "Торрент-файл",
            "magnet": "Magnet-ссылка",
            "local": "Локальное видео",
        }.get(kind, "Видео")

        icon_box = QLabel()
        icon_box.setFixedSize(34, 34)
        icon_box.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_box.setPixmap(svg_pixmap(badge_icon_name, size=17, color="#d4d8e0"))
        icon_box.setToolTip(kind_tooltip)
        icon_box.setStyleSheet(
            "background: rgba(255,255,255,0.06); border-radius: 6px; border: 1px solid rgba(255,255,255,0.10);"
        )
        row.addWidget(icon_box)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(3)

        lbl_title = ElidedLabel(title, elide_mode=Qt.TextElideMode.ElideMiddle)
        lbl_title.setStyleSheet("font-size: 13px; font-weight: 600; color: #f2f4f8;")
        if tooltip_title:
            lbl_title.setToolTip(tooltip_title)
        _make_mouse_transparent(lbl_title)
        col.addWidget(lbl_title)

        sub_row = QHBoxLayout()
        sub_row.setContentsMargins(0, 0, 0, 0)
        sub_row.setSpacing(8)
        lbl_sub = ElidedLabel(subtitle, elide_mode=Qt.TextElideMode.ElideRight)
        lbl_sub.setStyleSheet("font-size: 11px; color: #8f96a3;")
        _make_mouse_transparent(lbl_sub)
        sub_row.addWidget(lbl_sub, 1)

        if is_completed:
            done_badge = QFrame()
            done_badge.setStyleSheet(
                "QFrame { background: rgba(52,211,153,0.14); border: 1px solid rgba(52,211,153,0.35);"
                " border-radius: 5px; }"
            )
            db_l = QHBoxLayout(done_badge)
            db_l.setContentsMargins(6, 1, 7, 1)
            db_l.setSpacing(4)
            db_ico = QLabel()
            db_ico.setPixmap(svg_pixmap("check", size=11, color="#6ee7b7"))
            db_ico.setStyleSheet("border: none; background: transparent;")
            db_txt = QLabel("Просмотрено")
            db_txt.setStyleSheet("font-size: 10px; font-weight: 600; color: #6ee7b7; border: none; background: transparent;")
            db_l.addWidget(db_ico)
            db_l.addWidget(db_txt)
            _make_mouse_transparent(done_badge)
            _make_mouse_transparent(db_ico)
            _make_mouse_transparent(db_txt)
            sub_row.addWidget(done_badge, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        col.addLayout(sub_row)

        if not is_completed and progress_pct > 0:
            bar = QProgressBar()
            bar.setObjectName("cardProg")
            bar.setRange(0, 100)
            bar.setValue(max(2, min(100, int(progress_pct))))
            bar.setTextVisible(False)
            _make_mouse_transparent(bar)
            col.addWidget(bar)

        row.addLayout(col, 1)

        self.btn_more = QPushButton("")
        self.btn_more.setObjectName("iconBtn")
        self.btn_more.setFixedSize(28, 28)
        self.btn_more.setIcon(svg_icon("more", size=15, color="#94a3b8", active_color="#ffffff"))
        self.btn_more.setIconSize(QSize(15, 15))
        self.btn_more.setToolTip("Действия")
        self.btn_more.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_more.clicked.connect(self._emit_more_menu)
        row.addWidget(self.btn_more, 0, Qt.AlignmentFlag.AlignVCenter)

    def _emit_more_menu(self) -> None:
        if self._on_select is not None:
            self._on_select()
        if self._on_menu is not None:
            pos = self.btn_more.mapToGlobal(QPoint(0, self.btn_more.height() + 2))
            self._on_menu(pos)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._on_select is not None:
            self._on_select()
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed_left = True
            event.accept()
            return
        if event.button() == Qt.MouseButton.RightButton and self._on_menu is not None:
            self._on_menu(event.globalPosition().toPoint())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._pressed_left:
            self._pressed_left = False
            if self.rect().contains(event.position().toPoint()) and self._on_open is not None:
                self._on_open()
            event.accept()
            return
        super().mouseReleaseEvent(event)
