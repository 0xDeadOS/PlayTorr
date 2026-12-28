"""Общие UI-утилиты и виджеты стартового экрана PlayTorr."""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import QPoint, QSize, Qt
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QContextMenuEvent,
    QFontMetrics,
    QKeyEvent,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPixmap,
)
from PySide6.QtWidgets import (
    QDialog,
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


def format_relative_time(timestamp: float | None, now: float | None = None) -> str:
    """Форматирует давность события на русском языке."""
    if timestamp is None:
        return ""
    try:
        ts = float(timestamp)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    current = time.time() if now is None else float(now)
    diff = max(0.0, current - ts)
    if diff < 60:
        return "только что"
    if diff < 3600:
        return f"{int(diff // 60)} мин назад"
    if diff < 86400:
        return f"{int(diff // 3600)} ч назад"
    days = int(diff // 86400)
    if days == 1:
        return "вчера"
    if days < 30:
        if 11 <= (days % 100) <= 14:
            unit = "дней"
        elif days % 10 == 1:
            unit = "день"
        elif days % 10 in (2, 3, 4):
            unit = "дня"
        else:
            unit = "дней"
        return f"{days} {unit} назад"
    if days < 365:
        months = max(1, days // 30)
        return f"{months} мес. назад"
    years = max(1, days // 365)
    if 11 <= (years % 100) <= 14:
        unit = "лет"
    elif years % 10 == 1:
        unit = "год"
    elif years % 10 in (2, 3, 4):
        unit = "года"
    else:
        unit = "лет"
    return f"{years} {unit} назад"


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


def format_remaining_time(position_sec: float | None, duration_sec: float | None) -> str:
    """Форматирует оставшееся время просмотра на русском языке."""
    if duration_sec is None:
        return ""
    try:
        dur = float(duration_sec)
        pos = max(0.0, float(position_sec or 0.0))
    except (TypeError, ValueError):
        return ""
    if dur <= 0:
        return ""
    remaining = max(0.0, dur - pos)
    if remaining < 60:
        return "осталось < 1 мин"
    total_mins = int(round(remaining / 60.0))
    if total_mins < 60:
        return f"осталось {total_mins} мин"
    hours, mins = divmod(total_mins, 60)
    if mins == 0:
        return f"осталось {hours} ч"
    return f"осталось {hours} ч {mins} мин"


def format_footer_cache_text(
    cache_bytes: int | None,
    quota_gb: int,
    free_bytes: int | None,
) -> str:
    """Форматирует строку состояния кэша и свободного места в футере."""
    free_part = f" · свободно {format_bytes(free_bytes)}" if (free_bytes is not None and free_bytes >= 0) else ""
    q_gb = max(0, int(quota_gb or 0))
    if cache_bytes is None:
        if q_gb > 0:
            return f"Кэш: … из {q_gb} ГБ{free_part}"
        return f"Кэш: …{free_part}"
    cb = max(0, int(cache_bytes))
    if q_gb > 0:
        if cb == 0:
            return f"Кэш: 0 из {q_gb} ГБ{free_part}"
        if cb >= 1024 ** 3:
            gb = cb / (1024 ** 3)
            used_str = f"{gb:.0f}" if gb >= 100 else f"{gb:.1f}"
            return f"Кэш: {used_str} из {q_gb} ГБ{free_part}"
        return f"Кэш: {format_bytes(cb)} из {q_gb} ГБ{free_part}"
    return f"Кэш: {format_bytes(cb)}{free_part}"


def format_footer_network_text(seeding_enabled: bool, network_interface: str) -> str:
    """Форматирует состояние раздачи и выбранного сетевого интерфейса."""
    seed_part = "Раздача вкл" if seeding_enabled else "Раздача выкл"
    iface = (network_interface or "").strip()
    iface_part = f"Интерфейс: {iface}" if iface else "Интерфейс: авто"
    return f"{seed_part} · {iface_part}"


MAGNET_NO_PEERS_HINT_SEC = 30.0


def format_magnet_wait_state(
    num_peers: int,
    num_seeds: int,
    elapsed_sec: float,
    has_metadata: bool = False,
) -> tuple[str, str]:
    """Возвращает (meta_text, hint_text) для карточки ожидания метаданных magnet."""
    peers = max(0, int(num_peers or 0))
    seeds = max(0, int(num_seeds or 0))
    has_peers = (peers > 0) or (seeds > 0)
    if has_metadata or has_peers:
        return (f"Получаем список файлов · Пиры: {peers} / Сиды: {seeds}", "")
    meta_text = f"Ищем пиров · Пиры: {peers} / Сиды: {seeds}"
    hint_text = (
        "Пиры и метаданные пока не найдены. Проверьте ссылку, подключение к сети и выбранный сетевой интерфейс в настройках."
        if float(elapsed_sec or 0.0) >= MAGNET_NO_PEERS_HINT_SEC
        else ""
    )
    return (meta_text, hint_text)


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


def poster_path_for_key(data_dir: Path, history_key: str) -> Path | None:
    """Возвращает путь к JPEG-кадру постера в data/posters/<sha1(ключ)>.jpg."""
    raw = str(history_key or "").strip()
    if not raw:
        return None
    if raw.lower().startswith("local:"):
        norm = f"local:{os.path.normcase(raw[6:])}"
    else:
        norm = raw.lower()
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()
    return Path(data_dir) / "posters" / f"{digest}.jpg"


def delete_poster_for_key(data_dir: Path, history_key: str) -> None:
    """Безопасно удаляет сохранённый кадр постера для указанного ключа истории."""
    path = poster_path_for_key(data_dir, history_key)
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


class PosterPreview(QWidget):
    """Превью кадра 16:9 с закруглёнными углами и нейтральной заглушкой."""

    def __init__(self, width: int = 224, height: int = 126, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(width, height)
        self._pixmap: QPixmap | None = None
        self._poster_path: str = ""
        self._poster_mtime_ns: int = -1
        self._placeholder_icon = svg_pixmap("brand_play", size=34, color="#475569")

    def set_poster(self, poster_path: str | Path | None) -> None:
        path_str = str(poster_path) if poster_path else ""
        if path_str:
            try:
                st = Path(path_str).stat()
                if st.st_size > 0:
                    if path_str == self._poster_path and st.st_mtime_ns == self._poster_mtime_ns:
                        return
                    pix = QPixmap(path_str)
                    if not pix.isNull():
                        self._pixmap = pix
                        self._poster_path = path_str
                        self._poster_mtime_ns = st.st_mtime_ns
                        self.update()
                        return
            except OSError:
                pass
        if self._pixmap is None and self._poster_path == "" and self._poster_mtime_ns == -1:
            return
        self._pixmap = None
        self._poster_path = ""
        self._poster_mtime_ns = -1
        self.update()

    def has_poster(self) -> bool:
        return self._pixmap is not None and not self._pixmap.isNull()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        rect = self.rect().adjusted(0, 0, -1, -1)
        clip = QPainterPath()
        clip.addRoundedRect(float(rect.x()), float(rect.y()), float(rect.width()), float(rect.height()), 10.0, 10.0)
        painter.save()
        painter.setClipPath(clip)

        if self._pixmap is not None and not self._pixmap.isNull():
            scaled = self._pixmap.scaled(
                self.size(),
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            sx = max(0, (scaled.width() - self.width()) // 2)
            sy = max(0, (scaled.height() - self.height()) // 2)
            painter.drawPixmap(0, 0, scaled, sx, sy, self.width(), self.height())
        else:
            grad = QLinearGradient(0.0, 0.0, float(self.width()), float(self.height()))
            grad.setColorAt(0.0, QColor("#1b1f27"))
            grad.setColorAt(1.0, QColor("#12151b"))
            painter.fillRect(self.rect(), grad)
            ix = (self.width() - self._placeholder_icon.width()) // 2
            iy = (self.height() - self._placeholder_icon.height()) // 2
            painter.drawPixmap(ix, iy, self._placeholder_icon)

        painter.restore()
        painter.setPen(QColor("#2a2e36"))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, 10.0, 10.0)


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


class ContinueCard(QFrame):
    """Карточка быстрого продолжения самого свежего незавершённого просмотра."""

    def __init__(
        self,
        on_continue=None,
        on_episodes=None,
        on_menu=None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("continueCard")
        self._on_continue = on_continue
        self._on_episodes = on_episodes
        self._on_menu = on_menu

        root_layout = QHBoxLayout(self)
        root_layout.setContentsMargins(16, 16, 18, 16)
        root_layout.setSpacing(18)

        self.poster_preview = PosterPreview(width=224, height=126)
        root_layout.addWidget(self.poster_preview, 0, Qt.AlignmentFlag.AlignVCenter)

        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        root_layout.addLayout(layout, 1)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)
        lbl_kicker = QLabel("ПРОДОЛЖИТЬ")
        lbl_kicker.setStyleSheet(
            "font-size: 11px; font-weight: 700; color: #5ab0ff;"
            " letter-spacing: 0.6px; border: none; background: transparent;"
        )
        self.lbl_ago = QLabel("")
        self.lbl_ago.setStyleSheet("font-size: 12px; color: #a4abb8; border: none; background: transparent;")
        self.btn_more = QPushButton("")
        self.btn_more.setObjectName("iconBtn")
        self.btn_more.setFixedSize(28, 28)
        self.btn_more.setIcon(svg_icon("more", size=15, color="#a4abb8", active_color="#ffffff"))
        self.btn_more.setIconSize(QSize(15, 15))
        self.btn_more.setToolTip("Действия")
        self.btn_more.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_more.clicked.connect(self._emit_more_menu)

        top_row.addWidget(lbl_kicker, 0, Qt.AlignmentFlag.AlignVCenter)
        top_row.addStretch(1)
        top_row.addWidget(self.lbl_ago, 0, Qt.AlignmentFlag.AlignVCenter)
        top_row.addWidget(self.btn_more, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(top_row)

        self.lbl_title = ElidedLabel("", elide_mode=Qt.TextElideMode.ElideRight)
        self.lbl_title.setStyleSheet(
            "font-size: 18px; font-weight: 700; color: #f2f4f8; border: none; background: transparent;"
        )
        layout.addWidget(self.lbl_title)

        self.lbl_episode = ElidedLabel("", elide_mode=Qt.TextElideMode.ElideRight)
        self.lbl_episode.setStyleSheet(
            "font-size: 13px; font-weight: 500; color: #a4abb8; border: none; background: transparent;"
        )
        layout.addWidget(self.lbl_episode)

        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("continueProg")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setTextVisible(False)
        layout.addWidget(self.progress_bar)

        self.lbl_time = QLabel("")
        self.lbl_time.setStyleSheet("font-size: 12px; color: #a4abb8; border: none; background: transparent;")
        layout.addWidget(self.lbl_time)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 2, 0, 0)
        btn_row.setSpacing(10)

        self.btn_continue = QPushButton("Продолжить")
        self.btn_continue.setObjectName("primaryBtn")
        self.btn_continue.setIcon(svg_icon("play", size=14, color="#0d0e11", active_color="#000000"))
        self.btn_continue.setIconSize(QSize(14, 14))
        self.btn_continue.setMinimumHeight(44)
        self.btn_continue.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_continue.clicked.connect(self._emit_continue)

        self.btn_episodes = QPushButton("Все серии")
        self.btn_episodes.setObjectName("actionTileBtn")
        self.btn_episodes.setIcon(svg_icon("episodes", size=15, color="#f2f4f8", active_color="#ffffff"))
        self.btn_episodes.setIconSize(QSize(15, 15))
        self.btn_episodes.setMinimumHeight(44)
        self.btn_episodes.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_episodes.clicked.connect(self._emit_episodes)

        btn_row.addWidget(self.btn_continue)
        btn_row.addWidget(self.btn_episodes)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)

    def set_entry(
        self,
        *,
        title: str,
        tooltip_title: str,
        ep_label: str,
        time_text: str,
        ago_text: str,
        progress_pct: int,
        show_progress: bool,
        continue_btn_text: str,
        show_episodes: bool,
        poster_path: str | Path | None = None,
    ) -> None:
        self.poster_preview.set_poster(poster_path)
        self.lbl_title.setText(title)
        tip = tooltip_title or title
        self.lbl_title.setToolTip(tip)
        self.setToolTip(tip)

        self.lbl_episode.setText(ep_label)
        self.lbl_episode.setVisible(bool(ep_label))

        self.lbl_ago.setText(ago_text)
        self.lbl_ago.setVisible(bool(ago_text))

        if show_progress:
            val = max(2, min(100, int(progress_pct))) if progress_pct > 0 else 0
            self.progress_bar.setValue(val)
            self.progress_bar.show()
        else:
            self.progress_bar.hide()

        self.lbl_time.setText(time_text)
        self.lbl_time.setVisible(bool(time_text))

        self.btn_continue.setText(continue_btn_text)
        self.btn_episodes.setVisible(bool(show_episodes))

    def _emit_continue(self) -> None:
        if self._on_continue is not None:
            self._on_continue()

    def _emit_episodes(self) -> None:
        if self._on_episodes is not None:
            self._on_episodes()

    def _emit_more_menu(self) -> None:
        if self._on_menu is not None:
            pos = self.btn_more.mapToGlobal(QPoint(0, self.btn_more.height() + 2))
            self._on_menu(pos)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        if self._on_menu is not None:
            self._on_menu(event.globalPos())
            event.accept()
            return
        super().contextMenuEvent(event)


class ActiveSessionCard(QFrame):
    """Карточка активной сессии в едином стиле с ContinueCard."""

    def __init__(
        self,
        on_resume=None,
        on_stop=None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("continueCard")
        self._on_resume = on_resume
        self._on_stop = on_stop

        root_layout = QHBoxLayout(self)
        root_layout.setContentsMargins(16, 16, 18, 16)
        root_layout.setSpacing(18)

        self.poster_preview = PosterPreview(width=224, height=126)
        root_layout.addWidget(self.poster_preview, 0, Qt.AlignmentFlag.AlignVCenter)

        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        root_layout.addLayout(layout, 1)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)
        lbl_kicker = QLabel("СЕЙЧАС ОТКРЫТО")
        lbl_kicker.setStyleSheet(
            "font-size: 11px; font-weight: 700; color: #5ab0ff;"
            " letter-spacing: 0.6px; border: none; background: transparent;"
        )
        self.lbl_meta = ElidedLabel("", elide_mode=Qt.TextElideMode.ElideRight)
        self.lbl_meta.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.lbl_meta.setStyleSheet(
            "font-size: 12px; font-weight: 600; color: #5ab0ff; border: none; background: transparent;"
        )
        top_row.addWidget(lbl_kicker, 0, Qt.AlignmentFlag.AlignVCenter)
        top_row.addSpacing(8)
        top_row.addWidget(self.lbl_meta, 1, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(top_row)

        self.lbl_title = ElidedLabel("Активная сессия", elide_mode=Qt.TextElideMode.ElideRight)
        self.lbl_title.setStyleSheet(
            "font-size: 18px; font-weight: 700; color: #f2f4f8; border: none; background: transparent;"
        )
        layout.addWidget(self.lbl_title)

        self.lbl_episode = ElidedLabel("", elide_mode=Qt.TextElideMode.ElideRight)
        self.lbl_episode.setStyleSheet(
            "font-size: 13px; font-weight: 500; color: #a4abb8; border: none; background: transparent;"
        )
        layout.addWidget(self.lbl_episode)

        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("continueProg")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setTextVisible(False)
        layout.addWidget(self.progress_bar)

        self.lbl_time = QLabel("")
        self.lbl_time.setStyleSheet("font-size: 12px; color: #a4abb8; border: none; background: transparent;")
        layout.addWidget(self.lbl_time)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 2, 0, 0)
        btn_row.setSpacing(10)

        self.btn_resume = QPushButton("Вернуться")
        self.btn_resume.setObjectName("primaryBtn")
        self.btn_resume.setIcon(svg_icon("play", size=14, color="#0d0e11", active_color="#000000"))
        self.btn_resume.setIconSize(QSize(14, 14))
        self.btn_resume.setMinimumHeight(44)
        self.btn_resume.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_resume.clicked.connect(self._emit_resume)

        self.btn_stop = QPushButton("Остановить")
        self.btn_stop.setObjectName("dangerBtn")
        self.btn_stop.setMinimumHeight(44)
        self.btn_stop.setStyleSheet(
            "QPushButton#dangerBtn { border-radius: 10px; padding: 0 16px; font-weight: 600; }"
        )
        self.btn_stop.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_stop.clicked.connect(self._emit_stop)

        btn_row.addWidget(self.btn_resume)
        btn_row.addWidget(self.btn_stop)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)

    def set_session(
        self,
        *,
        title: str,
        tooltip_title: str,
        ep_label: str,
        meta_text: str,
        meta_color: str,
        time_text: str,
        progress_pct: int,
        show_progress: bool,
        resume_btn_text: str,
        poster_path: str | Path | None = None,
    ) -> None:
        self.poster_preview.set_poster(poster_path)
        self.lbl_title.setText(title)
        tip = tooltip_title or title
        self.lbl_title.setToolTip(tip)
        self.setToolTip(tip)

        self.lbl_episode.setText(ep_label)
        self.lbl_episode.setVisible(bool(ep_label))

        self.lbl_meta.setStyleSheet(
            f"font-size: 12px; font-weight: 600; color: {meta_color}; border: none; background: transparent;"
        )
        self.lbl_meta.setText(meta_text)
        self.lbl_meta.setVisible(bool(meta_text))

        if show_progress:
            val = max(2, min(100, int(progress_pct))) if progress_pct > 0 else 0
            self.progress_bar.setValue(val)
            self.progress_bar.show()
        else:
            self.progress_bar.hide()

        self.lbl_time.setText(time_text)
        self.lbl_time.setVisible(bool(time_text))

        self.btn_resume.setText(resume_btn_text)

    def _emit_resume(self) -> None:
        if self._on_resume is not None:
            self._on_resume()

    def _emit_stop(self) -> None:
        if self._on_stop is not None:
            self._on_stop()


class ShutdownDialog(QDialog):
    """Компактное окно статуса при сохранении и завершении приложения."""

    def __init__(self, status_text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._allow_close = False
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setStyleSheet(
            "QDialog { background: #16181d; border: 1px solid #2a2e36; border-radius: 12px; }"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 16)
        layout.setSpacing(10)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(10)

        ico = QLabel()
        ico.setPixmap(svg_pixmap("brand_play", size=20, color="#5ab0ff"))
        ico.setStyleSheet("border: none; background: transparent;")

        self.lbl_status = QLabel(status_text)
        self.lbl_status.setStyleSheet(
            "font-size: 13px; font-weight: 600; color: #f2f4f8; border: none; background: transparent;"
        )

        top_row.addWidget(ico, 0, Qt.AlignmentFlag.AlignVCenter)
        top_row.addWidget(self.lbl_status, 1, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(top_row)

        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("continueProg")
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedWidth(280)
        layout.addWidget(self.progress_bar)

    def center_on(self, center: QPoint) -> None:
        self.adjustSize()
        self.move(center.x() - self.width() // 2, center.y() - self.height() // 2)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            event.ignore()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._allow_close:
            event.ignore()
            return
        super().closeEvent(event)

    def force_close(self) -> None:
        self._allow_close = True
        self.close()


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
        status_text: str = "",
        status_kind: str = "",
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

        self.lbl_status: QLabel | None = None
        if status_text:
            status_color = {
                "on_disk": "#7ee2b0",
                "partial": "#5ab0ff",
                "missing": "#a4abb8",
                "local": "#a4abb8",
            }.get(status_kind, "#a4abb8")
            status_weight = "600" if status_kind in ("on_disk", "partial") else "500"
            lbl_status = QLabel(status_text)
            lbl_status.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            lbl_status.setStyleSheet(
                f"font-size: 11px; font-weight: {status_weight}; color: {status_color};"
                " border: none; background: transparent;"
            )
            _make_mouse_transparent(lbl_status)
            row.addWidget(lbl_status, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.lbl_status = lbl_status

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
