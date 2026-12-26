"""Главное окно PlayTorr (PySide6 + встроенный mpv + нативный Lua OSC)."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QCursor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDropEvent,
    QGuiApplication,
    QIcon,
    QKeyEvent,
    QMouseEvent,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from app import (
    EmbeddedBackendServer,
    delete_managed_path,
)
from backend.smart_features import (
    SPEED_LADDER,
    UndoSeekStack,
    describe_track,
    lookup_external_skip_segments,
    match_track,
)
from backend.state_store import (
    compute_resume_position,
    is_position_completed,
    local_history_key,
)
from backend.torrent_manager import (
    extract_info_hash_from_magnet,
    extract_info_hash_from_torrent_bytes,
    inspect_torrent_files,
)
from desktop.dialogs import EpisodePickerDialog, SettingsDialog
from desktop.icons import svg_icon, svg_pixmap
from desktop.mpv_controller import MpvController
from desktop.start_view import (
    SUB_EXTS,
    VIDEO_EXTS,
    ElidedLabel,
    HistoryItemWidget,
    _enable_windows_dark_titlebar,
    _natural_sort_key,
    _path_size_bytes,
    _reveal_in_explorer,
    _set_prevent_sleep,
    format_bytes,
    format_time,
)
from desktop.styles import APP_QSS, MENU_QSS

logger = logging.getLogger("torrentvideop.ui")

# Windows Virtual-Key коды для раскладконезависимых хоткеев (ЙЦУКЕН <-> QWERTY)
_VK_TO_KEY = {
    0x4B: Qt.Key.Key_K,
    0x4D: Qt.Key.Key_M,
    0x46: Qt.Key.Key_F,
    0x4E: Qt.Key.Key_N,
    0x50: Qt.Key.Key_P,
    0x43: Qt.Key.Key_C,
    0x45: Qt.Key.Key_E,
    0x48: Qt.Key.Key_H,
    0x5A: Qt.Key.Key_Z,
    0x58: Qt.Key.Key_X,
    0x53: Qt.Key.Key_S,
    0x49: Qt.Key.Key_I,
    0x4A: Qt.Key.Key_J,
    0x4C: Qt.Key.Key_L,
    0xDB: Qt.Key.Key_BracketLeft,
    0xDD: Qt.Key.Key_BracketRight,
    0xBC: Qt.Key.Key_Comma,
    0xBE: Qt.Key.Key_Period,
}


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


class MainWindow(QMainWindow):
    """Главное нативное окно PlayTorr."""

    externalSkipReady = Signal(str, list)  # source_key, chapters
    subtitleDownloaded = Signal(str, str, str)  # expected_source_key, file_path, title
    torrentUrlFetched = Signal(int, object, str)  # req_id, tmp_path | None, error

    def __init__(self, backend: EmbeddedBackendServer, startup_target: str | None = None) -> None:
        super().__init__()
        self.backend = backend
        self.setWindowTitle("PlayTorr")
        saved_settings = self.backend.store.get_settings()
        win_w = max(780, int(saved_settings.get("window_width", 1240) or 1240))
        win_h = max(480, int(saved_settings.get("window_height", 740) or 740))
        self.resize(win_w, win_h)
        saved_x = saved_settings.get("window_x")
        saved_y = saved_settings.get("window_y")
        if saved_x is not None and saved_y is not None:
            try:
                cand = QRect(int(saved_x), int(saved_y), win_w, win_h)
                visible_on_screen = False
                for scr in QGuiApplication.screens():
                    avail = scr.availableGeometry()
                    inter = cand.intersected(avail)
                    if inter.width() >= 120 and inter.height() >= 80 and cand.top() >= avail.top() - 10:
                        visible_on_screen = True
                        break
                if visible_on_screen:
                    self.move(int(saved_x), int(saved_y))
            except (TypeError, ValueError):
                pass
        self.setMinimumSize(780, 480)
        self.setAcceptDrops(True)
        self.setStyleSheet(APP_QSS)
        self._restore_maximized = bool(saved_settings.get("window_maximized", False))
        self._url_fetch_seq = 0
        self._url_fetch_from_input = False
        self._input_feedback_is_error = False
        self._force_start_from_zero = False
        self._pending_magnet_pick: dict[str, Any] | None = None
        self._saved_volume = max(0.0, min(130.0, float(saved_settings.get("volume", 100.0) or 100.0)))
        self._saved_muted = bool(saved_settings.get("muted", False))
        self._always_on_top = False
        self._is_buffering = False
        self._sub_delay_sec = 0.0
        self._last_saved_vol_state: tuple[int, bool] | None = None
        self._history_filter_kind = "all"
        self._history_search_query = ""
        self._disk_size_cache: dict[str, tuple[float, int]] = {}

        icon_path = Path(__file__).resolve().parent.parent / "assets" / "icon.ico"
        if icon_path.is_file():
            self.setWindowIcon(QIcon(str(icon_path)))

        self.mpv = MpvController(self)
        self.undo_stack = UndoSeekStack()

        # Состояние текущей сессии
        self._mode = "start"  # "start" | "player"
        self._source_kind = ""  # "torrent" | "local"
        self._source_key = ""
        self._info_hash: str | None = None
        self._active_episode_index: int | None = None
        self._active_file_index: int | None = None
        self._last_loaded_key = ""
        self._episodes: list[dict[str, Any]] = []
        self._chapters: list[dict[str, Any]] = []
        self._audio_tracks: list[dict[str, Any]] = []
        self._sub_tracks: list[dict[str, Any]] = []
        self._audio_wish: dict[str, Any] | None = None
        self._sub_wish: dict[str, Any] | str | None = None
        self._file_loaded_for_key = ""
        self._audio_wish_applied_key = ""
        self._sub_wish_applied_key = ""
        self._current_media_url = ""
        self._aniskip_queried_for: set[str] = set()
        self._attached_torrent_subs: set[tuple[str, int]] = set()
        self._skip_dismissed_idx = -1
        self._local_path: Path | None = None
        self._pending_resume_sec: float | None = None
        self._resume_fallback_tried = False
        self._episode_completed = False
        self._next_ep_countdown = 0
        self._temp_subs_dir = Path(tempfile.gettempdir()) / "torrentvideop_subs"
        self._cleanup_old_temp_subs()

        # Состояние нативного OSC внутри mpv (desktop/mpv_osc.lua)
        self._native_osc = True
        self._last_osc_json = ""
        self._osc_buffer_text = ""
        self._osc_resume_text = ""
        self._osc_skip_label = ""
        self._osc_skip_to = 0.0
        self._osc_skip_idx = -1
        self._osc_next_ep_text = ""
        self._osc_title = ""
        self._osc_speed_text = ""
        self._osc_peers_text = ""
        self._osc_prog_text = ""
        self._osc_hw_text = ""
        self._osc_ranges: list[list[float]] = []

        # Центральный стек: Стартовый экран | Видеоповерхность
        self.stack = QStackedWidget()
        self.setCentralWidget(self.stack)

        self._build_start_view()
        self.video_surface = VideoSurface(self)
        self.stack.addWidget(self.video_surface)

        self._wire_signals()

        # Таймеры
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(500)
        self._poll_timer.timeout.connect(self._poll_torrent_status)
        self._poll_timer.start()

        self._save_timer = QTimer(self)
        self._save_timer.setInterval(5000)
        self._save_timer.timeout.connect(self._save_progress)
        self._save_timer.start()

        self._vol_save_timer = QTimer(self)
        self._vol_save_timer.setSingleShot(True)
        self._vol_save_timer.setInterval(400)
        self._vol_save_timer.timeout.connect(self._flush_volume_settings)

        self._resume_timer = QTimer(self)
        self._resume_timer.setSingleShot(True)
        self._resume_timer.setInterval(10000)
        self._resume_timer.timeout.connect(self._hide_resume_banner)

        self._next_ep_timer = QTimer(self)
        self._next_ep_timer.setInterval(1000)
        self._next_ep_timer.timeout.connect(self._tick_next_episode)

        self._startup_target = startup_target
        self._mpv_started = False
        self._refresh_history()

    def _build_start_view(self) -> None:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(28, 26, 28, 24)
        outer.setSpacing(0)

        content_wrap = QWidget()
        content_wrap.setMaximumWidth(780)
        content_wrap.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(content_wrap)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(20)

        # Верхняя строка: логотип + название + настройки
        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(12)
        hdr_icon = QLabel()
        hdr_icon.setPixmap(svg_pixmap("brand_play", size=34, color="#f2f4f8"))
        brand_col = QVBoxLayout()
        brand_col.setSpacing(1)
        hdr_text = QLabel("PlayTorr")
        hdr_text.setStyleSheet("font-size: 22px; font-weight: 700; color: #f2f4f8; letter-spacing: -0.3px;")
        sub = QLabel("Встроенный mpv  •  4K HEVC / HDR  •  Последовательный стриминг")
        sub.setStyleSheet("font-size: 12px; color: #8f96a3;")
        brand_col.addWidget(hdr_text)
        brand_col.addWidget(sub)

        btn_settings = QPushButton("Настройки")
        btn_settings.setIcon(svg_icon("settings", size=15, color="#d4d8e0", active_color="#ffffff"))
        btn_settings.setIconSize(QSize(15, 15))
        btn_settings.setMinimumHeight(34)
        btn_settings.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_settings.clicked.connect(self.open_settings)

        hdr_row.addWidget(hdr_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        hdr_row.addLayout(brand_col, 1)
        hdr_row.addWidget(btn_settings, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(hdr_row)

        # Карточка открытия источника
        card = QFrame()
        card.setStyleSheet(
            "QFrame { background: #14161a; border: 1px solid rgba(255,255,255,0.10);"
            " border-radius: 8px; }"
        )
        cl = QVBoxLayout(card)
        cl.setContentsMargins(18, 18, 18, 14)
        cl.setSpacing(12)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.start_magnet_input = QLineEdit()
        self.start_magnet_input.setPlaceholderText("Вставьте magnet-ссылку, URL на .torrent или путь к файлу / папке…")
        self.start_magnet_input.returnPressed.connect(self._on_start_magnet)
        self.start_magnet_input.textChanged.connect(self._on_start_input_text_changed)
        btn_paste = QPushButton("Вставить")
        btn_paste.setIcon(svg_icon("clipboard", size=14, color="#d4d8e0", active_color="#ffffff"))
        btn_paste.setIconSize(QSize(14, 14))
        btn_paste.setMinimumHeight(38)
        btn_paste.setToolTip("Вставить ссылку из буфера обмена (Ctrl+V)")
        btn_paste.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_paste.clicked.connect(self._paste_from_clipboard)
        btn_go = QPushButton("Смотреть")
        btn_go.setObjectName("primaryBtn")
        btn_go.setIcon(svg_icon("play", size=14, color="#0d0e11", active_color="#000000"))
        btn_go.setIconSize(QSize(14, 14))
        btn_go.setMinimumHeight(38)
        btn_go.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_go.clicked.connect(self._on_start_magnet)
        self.btn_start_go = btn_go
        row.addWidget(self.start_magnet_input, 1)
        row.addWidget(btn_paste)
        row.addWidget(btn_go)
        cl.addLayout(row)

        self.lbl_input_feedback = QLabel("")
        self.lbl_input_feedback.setWordWrap(True)
        self.lbl_input_feedback.setStyleSheet("color: #fb7185; font-size: 11px; border: none; background: transparent;")
        self.lbl_input_feedback.hide()
        cl.addWidget(self.lbl_input_feedback)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        btn_open_torrent = QPushButton("Открыть .torrent файл")
        btn_open_torrent.setObjectName("actionTileBtn")
        btn_open_torrent.setIcon(svg_icon("file_torrent", size=16, color="#d4d8e0", active_color="#ffffff"))
        btn_open_torrent.setIconSize(QSize(16, 16))
        btn_open_torrent.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_open_torrent.clicked.connect(self._pick_torrent_file)

        btn_open_video = QPushButton("Локальное видео")
        btn_open_video.setObjectName("actionTileBtn")
        btn_open_video.setIcon(svg_icon("folder_video", size=16, color="#d4d8e0", active_color="#ffffff"))
        btn_open_video.setIconSize(QSize(16, 16))
        btn_open_video.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_open_video.clicked.connect(self._pick_local_video)

        btn_row.addWidget(btn_open_torrent, 1)
        btn_row.addWidget(btn_open_video, 1)
        cl.addLayout(btn_row)

        hint = QLabel("Или перетащите magnet, .torrent, видеофайл или папку прямо в окно плеера")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hint.setStyleSheet("color: #7a8290; font-size: 11px; border: none; background: transparent;")
        cl.addWidget(hint)

        layout.addWidget(card)

        # Баннер активной сессии при возврате на Главную
        self.active_session_card = QFrame()
        self.active_session_card.setObjectName("sectionCard")
        as_l = QHBoxLayout(self.active_session_card)
        as_l.setContentsMargins(14, 10, 14, 10)
        as_l.setSpacing(10)
        as_txt = QVBoxLayout()
        as_txt.setSpacing(3)
        self.lbl_active_title = ElidedLabel("Активная сессия", elide_mode=Qt.TextElideMode.ElideMiddle)
        self.lbl_active_title.setStyleSheet("font-size: 13px; font-weight: 600; color: #f2f4f8; border: none; background: transparent;")
        self.lbl_active_meta = QLabel("")
        self.lbl_active_meta.setStyleSheet("font-size: 11px; color: #38bdf8; border: none; background: transparent;")
        self.active_session_prog = QProgressBar()
        self.active_session_prog.setObjectName("cardProg")
        self.active_session_prog.setRange(0, 100)
        self.active_session_prog.setTextVisible(False)
        self.active_session_prog.setFixedHeight(4)
        self.active_session_prog.hide()
        as_txt.addWidget(self.lbl_active_title)
        as_txt.addWidget(self.lbl_active_meta)
        as_txt.addWidget(self.active_session_prog)
        btn_resume_session = QPushButton("Вернуться")
        btn_resume_session.setObjectName("primaryBtn")
        btn_resume_session.setMinimumHeight(32)
        btn_resume_session.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_resume_session.clicked.connect(self._return_to_active_session)
        btn_stop_session = QPushButton("Остановить")
        btn_stop_session.setObjectName("dangerBtn")
        btn_stop_session.setMinimumHeight(32)
        btn_stop_session.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_stop_session.clicked.connect(self._stop_active_session)
        as_l.addLayout(as_txt, 1)
        as_l.addWidget(btn_resume_session)
        as_l.addWidget(btn_stop_session)
        self.active_session_card.hide()
        layout.addWidget(self.active_session_card)

        # Карточка ожидания метаданных magnet на стартовом экране
        self.magnet_wait_card = QFrame()
        self.magnet_wait_card.setObjectName("sectionCard")
        mw_l = QHBoxLayout(self.magnet_wait_card)
        mw_l.setContentsMargins(14, 10, 14, 10)
        mw_l.setSpacing(10)
        mw_txt = QVBoxLayout()
        mw_txt.setSpacing(2)
        self.lbl_magnet_wait_title = ElidedLabel("Получение метаданных magnet…", elide_mode=Qt.TextElideMode.ElideMiddle)
        self.lbl_magnet_wait_title.setStyleSheet(
            "font-size: 13px; font-weight: 600; color: #f2f4f8; border: none; background: transparent;"
        )
        self.lbl_magnet_wait_meta = QLabel("Поиск пиров…")
        self.lbl_magnet_wait_meta.setStyleSheet(
            "font-size: 11px; color: #38bdf8; border: none; background: transparent;"
        )
        mw_txt.addWidget(self.lbl_magnet_wait_title)
        mw_txt.addWidget(self.lbl_magnet_wait_meta)
        btn_cancel_mw = QPushButton("Отмена")
        btn_cancel_mw.setObjectName("dangerBtn")
        btn_cancel_mw.setMinimumHeight(32)
        btn_cancel_mw.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_cancel_mw.clicked.connect(lambda: self._cancel_pending_magnet_pick(stop_torrent=True))
        mw_l.addLayout(mw_txt, 1)
        mw_l.addWidget(btn_cancel_mw)
        self.magnet_wait_card.hide()
        layout.addWidget(self.magnet_wait_card)

        # Секция «Продолжить просмотр»
        self.history_section = QWidget()
        hs_l = QVBoxLayout(self.history_section)
        hs_l.setContentsMargins(0, 4, 0, 0)
        hs_l.setSpacing(8)

        hist_hdr = QHBoxLayout()
        lbl_hist = QLabel("Продолжить просмотр")
        lbl_hist.setStyleSheet("font-size: 14px; font-weight: 600; color: #f2f4f8;")
        self.history_count_lbl = QLabel("")
        self.history_count_lbl.setStyleSheet(
            "background: rgba(255,255,255,0.07); color: #b8bfc9; border-radius: 5px;"
            " padding: 2px 7px; font-size: 11px; font-weight: 600;"
        )
        hist_hdr.addWidget(lbl_hist)
        hist_hdr.addWidget(self.history_count_lbl)
        hist_hdr.addStretch()
        hs_l.addLayout(hist_hdr)

        # Поиск и фильтры истории (показываются при >= 5 записях или активном фильтре)
        self.history_filter_bar = QWidget()
        hfb_l = QVBoxLayout(self.history_filter_bar)
        hfb_l.setContentsMargins(0, 0, 0, 2)
        hfb_l.setSpacing(6)
        self.history_search_input = QLineEdit()
        self.history_search_input.setPlaceholderText("Поиск по истории…")
        self.history_search_input.setClearButtonEnabled(True)
        self.history_search_input.setFixedHeight(32)
        self.history_search_input.textChanged.connect(self._on_history_filter_changed)
        hfb_l.addWidget(self.history_search_input)

        chips_row = QHBoxLayout()
        chips_row.setContentsMargins(0, 0, 0, 0)
        chips_row.setSpacing(6)
        self._history_filter_group = QButtonGroup(self)
        self._history_filter_group.setExclusive(True)
        self._history_filter_buttons: dict[str, QPushButton] = {}
        for f_key, f_label in (
            ("all", "Все"),
            ("torrents", "Торренты"),
            ("local", "Локальные"),
            ("unfinished", "Недосмотренные"),
        ):
            chip = QPushButton(f_label)
            chip.setObjectName("filterChip")
            chip.setCheckable(True)
            chip.setChecked(f_key == "all")
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.toggled.connect(lambda checked, k=f_key: self._on_history_filter_chip(k, checked))
            self._history_filter_group.addButton(chip)
            self._history_filter_buttons[f_key] = chip
            chips_row.addWidget(chip)
        chips_row.addStretch()
        hfb_l.addLayout(chips_row)
        self.history_filter_bar.hide()
        hs_l.addWidget(self.history_filter_bar)

        self.history_no_matches_lbl = QLabel("По вашему запросу ничего не найдено")
        self.history_no_matches_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.history_no_matches_lbl.setStyleSheet("color: #8f96a3; font-size: 12px; padding: 18px 0;")
        self.history_no_matches_lbl.hide()
        hs_l.addWidget(self.history_no_matches_lbl)

        self.history_list = QListWidget()
        self.history_list.setObjectName("historyList")
        self.history_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.history_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.history_list.setCursor(Qt.CursorShape.PointingHandCursor)
        self.history_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.history_list.customContextMenuRequested.connect(self._on_history_context_menu)
        self.history_list.itemClicked.connect(self._on_history_clicked)
        self.history_list.installEventFilter(self)
        hs_l.addWidget(self.history_list, 1)

        layout.addWidget(self.history_section, 1)

        # Заглушка пустой истории
        self.history_empty_card = QFrame()
        self.history_empty_card.setObjectName("sectionCard")
        he_l = QVBoxLayout(self.history_empty_card)
        he_l.setContentsMargins(24, 28, 24, 28)
        he_l.setSpacing(8)
        he_ico = QLabel()
        he_ico.setAlignment(Qt.AlignmentFlag.AlignCenter)
        he_ico.setPixmap(svg_pixmap("folder_video", size=34, color="#64748b"))
        he_ico.setStyleSheet("border: none; background: transparent;")
        he_title = QLabel("История просмотров пока пуста")
        he_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        he_title.setStyleSheet("font-size: 14px; font-weight: 600; color: #e2e8f0; border: none; background: transparent;")
        he_sub = QLabel(
            "Вставьте magnet-ссылку, откройте .torrent или перетащите видеофайл —\n"
            "здесь появятся ваши недавние просмотры."
        )
        he_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        he_sub.setStyleSheet("font-size: 12px; color: #8f96a3; border: none; background: transparent;")
        he_l.addWidget(he_ico)
        he_l.addWidget(he_title)
        he_l.addWidget(he_sub)
        self.history_empty_card.hide()
        layout.addWidget(self.history_empty_card, 0)

        layout.addStretch(0)

        # Футер стартового экрана: папка загрузок + свободное место
        self.start_footer = QFrame()
        self.start_footer.setStyleSheet(
            "QFrame { background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.08);"
            " border-radius: 8px; }"
        )
        sf_l = QHBoxLayout(self.start_footer)
        sf_l.setContentsMargins(12, 8, 10, 8)
        sf_l.setSpacing(10)
        sf_ico = QLabel()
        sf_ico.setPixmap(svg_pixmap("folder_open", size=14, color="#8f96a3"))
        sf_ico.setStyleSheet("border: none; background: transparent;")
        self.lbl_footer_dir = ElidedLabel("", elide_mode=Qt.TextElideMode.ElideMiddle)
        self.lbl_footer_dir.setStyleSheet("font-size: 11px; color: #94a3b8; border: none; background: transparent;")
        self.lbl_footer_free = QLabel("")
        self.lbl_footer_free.setStyleSheet("font-size: 11px; font-weight: 600; color: #cbd5e1; border: none; background: transparent;")
        btn_open_dl = QPushButton("Открыть папку")
        btn_open_dl.setMinimumHeight(28)
        btn_open_dl.setIcon(svg_icon("folder_open", size=13, color="#cbd5e1", active_color="#ffffff"))
        btn_open_dl.setIconSize(QSize(13, 13))
        btn_open_dl.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_open_dl.clicked.connect(self._open_download_dir)
        sf_l.addWidget(sf_ico)
        sf_l.addWidget(self.lbl_footer_dir, 1)
        sf_l.addWidget(self.lbl_footer_free)
        sf_l.addWidget(btn_open_dl)
        layout.addWidget(self.start_footer)
        self._refresh_start_footer()

        center_row = QHBoxLayout()
        center_row.addStretch(1)
        center_row.addWidget(content_wrap, 10)
        center_row.addStretch(1)
        outer.addLayout(center_row, 1)

        self.stack.addWidget(page)

        # Визуальный оверлей перетаскивания (Drag & Drop)
        self.dnd_overlay = QFrame(self)
        self.dnd_overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.dnd_overlay.setStyleSheet(
            "QFrame { background: rgba(10, 13, 20, 218);"
            " border: 2px dashed rgba(56, 189, 248, 0.85); border-radius: 12px; }"
        )
        dnd_l = QVBoxLayout(self.dnd_overlay)
        dnd_l.setAlignment(Qt.AlignmentFlag.AlignCenter)
        dnd_l.setSpacing(10)
        dnd_ico = QLabel()
        dnd_ico.setAlignment(Qt.AlignmentFlag.AlignCenter)
        dnd_ico.setPixmap(svg_pixmap("file_torrent", size=44, color="#38bdf8"))
        dnd_ico.setStyleSheet("border: none; background: transparent;")
        dnd_lbl = QLabel("Отпустите файл или ссылку для открытия")
        dnd_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        dnd_lbl.setStyleSheet("font-size: 18px; font-weight: 700; color: #f2f4f8; border: none; background: transparent;")
        dnd_sub = QLabel("Поддерживаются magnet:, .torrent, видеофайлы, папки и субтитры (.srt / .ass / .vtt)")
        dnd_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        dnd_sub.setStyleSheet("font-size: 12px; color: #94a3b8; border: none; background: transparent;")
        dnd_l.addWidget(dnd_ico)
        dnd_l.addWidget(dnd_lbl)
        dnd_l.addWidget(dnd_sub)
        self.dnd_overlay.hide()

    def _wire_signals(self) -> None:
        self.mpv.positionChanged.connect(self._on_position)
        self.mpv.durationChanged.connect(self._on_duration)
        self.mpv.pauseChanged.connect(self._on_pause_changed)
        self.mpv.bufferingChanged.connect(self._on_buffering)
        self.mpv.tracksChanged.connect(self._on_tracks_changed)
        self.mpv.chaptersChanged.connect(self._on_chapters_changed)
        self.mpv.eofReached.connect(self._on_eof)
        self.mpv.fileLoaded.connect(self._on_file_loaded)
        self.mpv.hwdecChanged.connect(self._on_hwdec_changed)
        self.mpv.volumeChanged.connect(self._on_volume_changed)
        self.mpv.errorOccurred.connect(self._on_mpv_error)
        self.mpv.clientMessage.connect(self._on_mpv_client_message)
        self.externalSkipReady.connect(self._apply_external_skip_segments)
        self.subtitleDownloaded.connect(self._on_subtitle_downloaded)
        self.torrentUrlFetched.connect(self._on_torrent_url_fetched)

    def ensure_mpv_started(self) -> None:
        if self._mpv_started:
            return
        hwnd = int(self.video_surface.winId())
        self.mpv.start(hwnd, native_osc=True)
        self._mpv_started = True
        self.mpv.set_volume(self._saved_volume)
        if self._saved_muted:
            self.mpv.set_mute(True)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        _enable_windows_dark_titlebar(self)
        if self._restore_maximized:
            self._restore_maximized = False
            self.showMaximized()
        if not self._mpv_started:
            try:
                self.ensure_mpv_started()
            except Exception as exc:
                QMessageBox.critical(self, "Ошибка mpv", str(exc))
        if self._startup_target:
            target = self._startup_target
            self._startup_target = None
            QTimer.singleShot(150, lambda: self.open_target(target))
        elif self._mode == "start":
            self.start_magnet_input.setFocus()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "dnd_overlay"):
            self.dnd_overlay.setGeometry(self.rect().adjusted(8, 8, -8, -8))

    def eventFilter(self, watched, event) -> bool:
        if watched is self.history_list and event.type() == QEvent.Type.KeyPress:
            k = event.key()
            if k in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                cur = self.history_list.currentItem()
                if cur is not None:
                    self._on_history_clicked(cur)
                    return True
            elif k == Qt.Key.Key_Delete:
                cur = self.history_list.currentItem()
                if cur is not None:
                    self._remove_history_item(cur.data(Qt.ItemDataRole.UserRole) or {}, delete_files=False)
                    return True
        return super().eventFilter(watched, event)

    # --- Открытие раздач и файлов ---

    def _get_last_open_dir(self) -> str:
        raw = str(self.backend.store.get_settings().get("last_open_dir") or "").strip()
        if raw:
            try:
                p = Path(raw)
                if p.is_dir():
                    return str(p)
            except OSError:
                pass
        return ""

    def _remember_open_dir(self, file_path: str | Path) -> None:
        try:
            parent = Path(file_path).resolve().parent
            if parent.is_dir():
                self.backend.store.update_settings(last_open_dir=str(parent))
        except OSError:
            pass

    def _set_start_input_feedback(self, text: str, is_error: bool = True) -> None:
        if not text:
            self._clear_start_input_feedback()
            return
        self._input_feedback_is_error = bool(is_error)
        if is_error:
            self.lbl_input_feedback.setStyleSheet(
                "color: #fb7185; font-size: 11px; border: none; background: transparent;"
            )
            self.start_magnet_input.setStyleSheet("QLineEdit { border: 1px solid rgba(251, 113, 133, 0.75); }")
        else:
            self.lbl_input_feedback.setStyleSheet(
                "color: #38bdf8; font-size: 11px; border: none; background: transparent;"
            )
            self.start_magnet_input.setStyleSheet("")
        self.lbl_input_feedback.setText(text)
        self.lbl_input_feedback.show()

    def _clear_start_input_feedback(self) -> None:
        self._input_feedback_is_error = False
        self.lbl_input_feedback.clear()
        self.lbl_input_feedback.hide()
        self.start_magnet_input.setStyleSheet("")

    def _on_start_input_text_changed(self, _text: str) -> None:
        if self._input_feedback_is_error:
            self._clear_start_input_feedback()
        if not self.btn_start_go.isEnabled():
            self._url_fetch_seq += 1
            self.btn_start_go.setEnabled(True)
            self._clear_start_input_feedback()

    def _show_open_error(self, message: str, inline: bool = False) -> None:
        if inline or self._mode == "start":
            self._set_start_input_feedback(message, is_error=True)
        else:
            QMessageBox.warning(self, "Ошибка открытия", message)

    def open_target(self, target: str, from_input: bool = False) -> bool:
        t = (target or "").strip()
        if not t:
            if from_input:
                self._show_open_error("Введите magnet-ссылку, URL на .torrent или путь к видео", inline=True)
            return False
        if t.lower().startswith("magnet:"):
            if extract_info_hash_from_magnet(t) is None:
                self._show_open_error("Некорректная magnet-ссылка (не найден info_hash)", inline=from_input)
                return False
            if from_input:
                self.start_magnet_input.clear()
                self._clear_start_input_feedback()
            self.open_magnet(t)
            return True
        if t.lower().startswith(("http://", "https://")):
            self._open_torrent_url(t, from_input=from_input)
            return True
        clean_path_str = t.strip('"').strip("'")
        try:
            p = Path(clean_path_str)
            is_dir = p.is_dir()
            is_file = p.is_file()
        except OSError:
            is_dir = False
            is_file = False
        if is_dir:
            videos = self._scan_folder_videos(p)
            if videos:
                if from_input:
                    self.start_magnet_input.clear()
                    self._clear_start_input_feedback()
                self.open_local_video(videos[0])
                return True
            self._show_open_error(f"В папке не найдено видеофайлов: {p.name or p}", inline=from_input)
            return False
        if is_file:
            ext = p.suffix.lower()
            if ext == ".torrent":
                if from_input:
                    self.start_magnet_input.clear()
                    self._clear_start_input_feedback()
                self.open_torrent_file(p)
                return True
            if ext in SUB_EXTS and self._mode == "player":
                self.ensure_mpv_started()
                self.mpv.add_subtitle(str(p.resolve()), title=p.name, select=True)
                self._show_osd(f"Субтитры подключены: {p.name}")
                return True
            if ext in VIDEO_EXTS:
                if from_input:
                    self.start_magnet_input.clear()
                    self._clear_start_input_feedback()
                self.open_local_video(p)
                return True
            self._show_open_error(f"Неподдерживаемый тип файла: {p.name}", inline=from_input)
            return False
        self._show_open_error(
            "Не удалось распознать ссылку или путь. Укажите magnet:, URL на .torrent или путь к файлу.",
            inline=from_input,
        )
        return False

    def _scan_folder_videos(self, folder: Path) -> list[Path]:
        if not folder.is_dir():
            return []
        files: list[Path] = []
        try:
            for entry in folder.iterdir():
                if entry.is_file() and entry.suffix.lower() in VIDEO_EXTS:
                    files.append(entry.resolve())
        except OSError:
            return []
        files.sort(key=lambda p: _natural_sort_key(p.name))
        return files

    def _paste_from_clipboard(self) -> None:
        text = (QGuiApplication.clipboard().text() or "").strip()
        if not text:
            self._set_start_input_feedback("Буфер обмена пуст", is_error=True)
            return
        self.start_magnet_input.setText(text)
        self.start_magnet_input.setFocus()
        low = text.lower()
        clean = text.strip('"').strip("'")
        try:
            looks_valid = (
                low.startswith(("magnet:", "http://", "https://"))
                or Path(clean).exists()
            )
        except OSError:
            looks_valid = False
        if not looks_valid:
            self._set_start_input_feedback(
                "Проверьте строку: ожидается magnet-ссылка, URL на .torrent или путь к файлу.",
                is_error=True,
            )

    def _open_torrent_url(self, url: str, from_input: bool = False) -> None:
        self._url_fetch_seq += 1
        req_id = self._url_fetch_seq
        self._url_fetch_from_input = from_input
        if self._mode == "start":
            self.btn_start_go.setEnabled(False)
            self._set_start_input_feedback("Скачивание .torrent-файла…", is_error=False)
        else:
            self._set_buffer_text("Скачивание .torrent файла...")

        def _fetch() -> None:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "TorrentVideoP/1.0"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    raw = resp.read(10 * 1024 * 1024 + 1)
                if len(raw) > 10 * 1024 * 1024:
                    raise ValueError("Файл .torrent слишком большой (> 10 МБ)")
                if extract_info_hash_from_torrent_bytes(raw) is None:
                    raise ValueError("По ссылке получен не .torrent-файл (возможно, это обычная веб-страница)")
                tmp_path = self._temp_subs_dir / f"remote_{int(time.time())}.torrent"
                self._temp_subs_dir.mkdir(parents=True, exist_ok=True)
                tmp_path.write_bytes(raw)
                self.torrentUrlFetched.emit(req_id, tmp_path, "")
            except Exception as exc:
                self.torrentUrlFetched.emit(req_id, None, str(exc))

        threading.Thread(target=_fetch, name="torrent_url_fetch", daemon=True).start()

    def _on_torrent_url_fetched(self, req_id: int, tmp_path: object, err: str) -> None:
        if req_id != self._url_fetch_seq:
            return
        self.btn_start_go.setEnabled(True)
        if err:
            self._set_buffer_text("")
            if self._mode == "player" and not self._current_media_url:
                self.go_home()
            if self._mode == "start":
                self._set_start_input_feedback(f"Не удалось загрузить .torrent: {err}", is_error=True)
            else:
                QMessageBox.warning(self, "Ошибка загрузки", err)
            return
        if isinstance(tmp_path, Path):
            self._clear_start_input_feedback()
            if self._url_fetch_from_input:
                self.start_magnet_input.clear()
            self.open_torrent_file(tmp_path)

    def _on_start_magnet(self) -> None:
        self.open_target(self.start_magnet_input.text(), from_input=True)

    def _pick_torrent_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Открыть .torrent", self._get_last_open_dir(), "Торренты (*.torrent)"
        )
        if path:
            self._remember_open_dir(path)
            self.open_torrent_file(Path(path))

    def _pick_local_video(self) -> None:
        exts = " ".join(f"*{e}" for e in sorted(VIDEO_EXTS))
        path, _ = QFileDialog.getOpenFileName(
            self, "Открыть видео", self._get_last_open_dir(), f"Видео ({exts});;Все файлы (*)"
        )
        if path:
            self._remember_open_dir(path)
            self.open_local_video(Path(path))

    def _open_download_dir(self) -> None:
        dl_dir = self.backend.store.get_download_dir()
        try:
            dl_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        _reveal_in_explorer(dl_dir)

    def _refresh_start_footer(self) -> None:
        if not hasattr(self, "lbl_footer_dir") or not hasattr(self, "lbl_footer_free"):
            return
        dl_dir = self.backend.store.get_download_dir()
        self.lbl_footer_dir.setText(f"Загрузки: {dl_dir}")
        try:
            usage = shutil.disk_usage(dl_dir if dl_dir.exists() else dl_dir.parent)
            free_bytes = int(usage.free)
            free_gb = free_bytes / (1024 ** 3)
            self.lbl_footer_free.setText(f"Свободно: {format_bytes(free_bytes)}")
            if free_gb < 5:
                col = "#fb7185"
            elif free_gb < 15:
                col = "#fbbf24"
            else:
                col = "#cbd5e1"
            self.lbl_footer_free.setStyleSheet(
                f"font-size: 11px; font-weight: 600; color: {col}; border: none; background: transparent;"
            )
        except OSError:
            self.lbl_footer_free.setText("")

    def _cancel_pending_magnet_pick(self, stop_torrent: bool = True) -> None:
        self._pending_magnet_pick = None
        if hasattr(self, "magnet_wait_card"):
            self.magnet_wait_card.hide()
        if stop_torrent and self._source_kind == "torrent":
            self._stop_active_session(save_progress=False)

    def _finish_pending_magnet_pick(self, st: dict[str, Any]) -> None:
        pending = self._pending_magnet_pick
        self._pending_magnet_pick = None
        if hasattr(self, "magnet_wait_card"):
            self.magnet_wait_card.hide()
        if not pending:
            return
        eps = st.get("episodes") or []
        if not eps:
            self._stop_active_session(save_progress=False)
            self._show_open_error("В magnet-раздаче не найдено видеофайлов", inline=True)
            return
        chosen_ep_idx = 0
        if len(eps) > 1:
            dlg = EpisodePickerDialog(
                title=str(st.get("name") or "Magnet-раздача"),
                episodes=eps,
                store=self.backend.store,
                info_hash=st.get("info_hash"),
                default_file_index=pending.get("default_fi"),
                parent=self,
            )
            if dlg.exec() != QDialog.DialogCode.Accepted:
                self._stop_active_session(save_progress=False)
                return
            sel_ep = dlg.selected_episode_index()
            chosen_ep_idx = int(sel_ep) if sel_ep is not None else 0

        self._force_start_from_zero = bool(pending.get("start_from_zero"))
        ih = st.get("info_hash") or pending.get("info_hash")
        if ih:
            self._info_hash = ih
            self.backend.store.update_progress(
                ih,
                st.get("name") or "Magnet-раздача",
                magnet_or_source=pending["magnet"],
                source_kind="magnet",
            )
        self.backend.call_sync(self.backend.torrent.select_episode, chosen_ep_idx)
        self.ensure_mpv_started()
        self._enter_player_mode()

    def open_magnet(
        self,
        magnet: str,
        preferred_file_index: int | None = None,
        force_picker: bool = False,
        start_from_zero: bool = False,
    ) -> None:
        self._save_progress()
        self._cancel_next_ep()
        self._audio_wish = None
        self._sub_wish = None
        self._reset_playback_state()
        self._source_kind = "torrent"
        try:
            magnet_clean = magnet.strip()
            ih_hint = extract_info_hash_from_magnet(magnet_clean)
            saved_fi: int | None = None
            if ih_hint:
                saved = self.backend.store.get_progress(ih_hint)
                if saved and saved.get("episode_file_index") is not None:
                    saved_fi = int(saved["episode_file_index"])
            if not force_picker and preferred_file_index is None and saved_fi is not None:
                preferred_file_index = saved_fi

            if preferred_file_index is not None and not force_picker:
                self._force_start_from_zero = bool(start_from_zero)
                self.ensure_mpv_started()
                self._enter_player_mode()
                self._set_buffer_text("Поиск пиров и метаданных...")
                st = self.backend.call_async(
                    self.backend.torrent.add_magnet(
                        magnet_clean, preferred_file_index=preferred_file_index, auto_select=True
                    )
                )
                self._info_hash = st.get("info_hash")
                if self._info_hash:
                    self.backend.store.update_progress(
                        self._info_hash,
                        st.get("name") or "Magnet-раздача",
                        magnet_or_source=magnet_clean,
                        source_kind="magnet",
                    )
                return

            st = self.backend.call_async(
                self.backend.torrent.add_magnet(magnet_clean, preferred_file_index=None, auto_select=False)
            )
            self._info_hash = st.get("info_hash")
            self._pending_magnet_pick = {
                "magnet": magnet_clean,
                "info_hash": self._info_hash,
                "force_picker": force_picker,
                "start_from_zero": start_from_zero,
                "default_fi": saved_fi,
            }
            if st.get("has_metadata"):
                self._finish_pending_magnet_pick(st)
                return
            self.lbl_magnet_wait_title.setText(st.get("name") or "Получение метаданных magnet…")
            self.lbl_magnet_wait_meta.setText(
                f"Пиры: {st.get('num_peers', 0)} / Сиды: {st.get('num_seeds', 0)}"
            )
            self.magnet_wait_card.show()
        except Exception as exc:
            self._pending_magnet_pick = None
            self.magnet_wait_card.hide()
            self._set_buffer_text("")
            self._source_kind = ""
            self.go_home()
            self._show_open_error(str(exc), inline=True)

    def open_torrent_file(
        self,
        path: Path,
        preferred_file_index: int | None = None,
        force_picker: bool = False,
        start_from_zero: bool = False,
    ) -> None:
        try:
            raw = path.read_bytes()
            meta = inspect_torrent_files(raw)
            ih_hint = (meta or {}).get("info_hash") or extract_info_hash_from_torrent_bytes(raw)
            saved_fi: int | None = None
            if ih_hint:
                saved = self.backend.store.get_progress(ih_hint)
                if saved and saved.get("episode_file_index") is not None:
                    saved_fi = int(saved["episode_file_index"])
            if preferred_file_index is None and not force_picker and saved_fi is not None:
                preferred_file_index = saved_fi

            if meta and len(meta.get("episodes") or []) > 1 and (force_picker or preferred_file_index is None):
                dlg = EpisodePickerDialog(
                    title=str(meta.get("name") or path.name),
                    episodes=meta["episodes"],
                    store=self.backend.store,
                    info_hash=ih_hint,
                    default_file_index=saved_fi,
                    parent=self,
                )
                if dlg.exec() != QDialog.DialogCode.Accepted:
                    return
                preferred_file_index = dlg.selected_file_index()

            self._force_start_from_zero = bool(start_from_zero)
            self.ensure_mpv_started()
            self._save_progress()
            self._cancel_next_ep()
            self._source_kind = "torrent"
            self._audio_wish = None
            self._sub_wish = None
            self._reset_playback_state()
            self._enter_player_mode()
            self._set_buffer_text(f"Открытие {path.name}...")

            saved_copy: Path | None = None
            if ih_hint:
                saved_copy = self.backend.store.save_torrent_copy(ih_hint, raw)
            st = self.backend.call_async(
                self.backend.torrent.add_torrent_bytes(
                    raw,
                    source_name=path.name,
                    preferred_file_index=preferred_file_index,
                )
            )
            self._info_hash = st.get("info_hash")
            if self._info_hash:
                if saved_copy is None:
                    saved_copy = self.backend.store.save_torrent_copy(self._info_hash, raw)
                orig_src: str | None = str(path.resolve())
                if path.resolve().parent == self.backend.store.torrents_dir:
                    orig_src = None
                self.backend.store.update_progress(
                    self._info_hash,
                    st.get("name") or path.name,
                    magnet_or_source=orig_src,
                    source_kind="torrent_file",
                    torrent_file_path=str(saved_copy),
                )
        except Exception as exc:
            self._set_buffer_text("")
            self._source_kind = ""
            self.go_home()
            self._show_open_error(str(exc), inline=True)

    def open_local_video(self, path: Path, build_playlist: bool = True, start_from_zero: bool = False) -> None:
        self.ensure_mpv_started()
        self._save_progress()
        self._cancel_next_ep()
        if self._source_kind == "torrent" or self._pending_magnet_pick is not None:
            self._pending_magnet_pick = None
            if hasattr(self, "magnet_wait_card"):
                self.magnet_wait_card.hide()
            try:
                self.backend.call_async(self.backend.torrent.stop_active_torrent(), timeout=8.0)
            except Exception:
                pass
        self._source_kind = "local"
        self._audio_wish = None
        self._sub_wish = None
        self._reset_playback_state()
        self._enter_player_mode()
        resolved = path.resolve()
        self._local_path = resolved
        self._source_key = local_history_key(resolved)
        self._last_loaded_key = self._source_key
        saved = self.backend.store.get_progress(self._source_key)
        resume_sec = 0.0
        if saved:
            self._audio_wish = saved.get("audio_wish")
            self._sub_wish = saved.get("sub_wish")
            if not start_from_zero:
                resume_sec = compute_resume_position(
                    saved.get("position_sec"),
                    saved.get("duration_sec"),
                    bool(saved.get("completed", False)),
                )
        self.backend.store.update_progress(
            info_hash=self._source_key,
            name=resolved.name,
            magnet_or_source=str(resolved),
            source_kind="local",
        )
        # Автоплейлист соседних видеофайлов в локальной папке
        if build_playlist:
            siblings = self._scan_folder_videos(resolved.parent)
            if len(siblings) >= 2:
                self._episodes = []
                for idx, fpath in enumerate(siblings):
                    is_act = os.path.normcase(str(fpath)) == os.path.normcase(str(resolved))
                    try:
                        fsize = int(fpath.stat().st_size)
                    except OSError:
                        fsize = 0
                    self._episodes.append(
                        {
                            "index": idx,
                            "file_index": idx,
                            "name": fpath.name,
                            "rel_path": fpath.name,
                            "path": str(fpath),
                            "size": fsize,
                            "progress": 1.0,
                            "is_active": is_act,
                            "is_prefetching": False,
                        }
                    )
                    if is_act:
                        self._active_episode_index = idx
                        self._active_file_index = idx
        self._osc_title = resolved.name
        self._osc_ranges = [[0.0, 1.0]]
        self._osc_speed_text = ""
        self._osc_peers_text = ""
        self._osc_prog_text = ""
        self._is_buffering = False
        self._set_buffer_text("")
        self._pending_resume_sec = resume_sec if resume_sec > 0 else None
        self._resume_fallback_tried = False
        self._file_loaded_for_key = ""
        self._audio_wish_applied_key = ""
        self._sub_wish_applied_key = ""
        self._sub_delay_sec = 0.0
        self._current_media_url = str(resolved)
        self.mpv.load_url(str(resolved), start_sec=resume_sec)
        if resume_sec > 0:
            self._show_resume_banner(resume_sec)
        else:
            self._hide_resume_banner()
        self._push_osc_state(force=True)

    def _reset_playback_state(self) -> None:
        self._info_hash = None
        self._local_path = None
        self._active_episode_index = None
        self._active_file_index = None
        self._last_loaded_key = ""
        self._episodes = []
        self._chapters = []
        self._audio_tracks = []
        self._sub_tracks = []
        self._file_loaded_for_key = ""
        self._audio_wish_applied_key = ""
        self._sub_wish_applied_key = ""
        self._skip_dismissed_idx = -1
        self._osc_skip_idx = -1
        self._osc_skip_label = ""
        self._osc_skip_to = 0.0
        self._pending_resume_sec = None
        self._resume_fallback_tried = False
        self._episode_completed = False
        self._attached_torrent_subs.clear()
        self.undo_stack.clear()
        self._hide_resume_banner()

    def _enter_player_mode(self) -> None:
        self._mode = "player"
        self.stack.setCurrentWidget(self.video_surface)
        self.video_surface.setFocus()
        self.video_surface.unsetCursor()
        self._push_osc_state(force=True)
        self.mpv.send_osc_command("show")

    def go_home(self) -> None:
        self._save_progress()
        try:
            self.backend.call_sync(self.backend.torrent.request_resume_save, flush=True)
        except Exception:
            pass
        self._cancel_next_ep()
        self.mpv.set_pause(True)
        if self._mpv_started:
            self.mpv.send_osc_command("reset-ui")
        _set_prevent_sleep(False)
        self._mode = "start"
        self.stack.setCurrentIndex(0)
        self._refresh_history()
        self._refresh_active_session_banner()
        self._refresh_start_footer()
        self.start_magnet_input.setFocus()

    def _refresh_active_session_banner(self) -> None:
        if self._mode != "start":
            return
        if self._source_kind == "torrent":
            st = self.backend.call_sync(self.backend.torrent.get_status)
            state = st.get("state")
            err = st.get("error")
            if state not in ("idle", None):
                self.lbl_active_title.setText(st.get("name") or "Magnet-раздача")
                pct = int(round((st.get("file_progress") or 0) * 100))
                peers = st.get("num_peers", 0)
                seeds = st.get("num_seeds", 0)
                if state == "error" or err:
                    self.lbl_active_meta.setStyleSheet(
                        "font-size: 11px; color: #fb7185; border: none; background: transparent;"
                    )
                    self.lbl_active_meta.setText(f"Ошибка раздачи: {err or 'неизвестная ошибка'}")
                    self.active_session_prog.hide()
                elif state == "metadata":
                    self.lbl_active_meta.setStyleSheet(
                        "font-size: 11px; color: #38bdf8; border: none; background: transparent;"
                    )
                    self.lbl_active_meta.setText(f"Получение метаданных…  •  Пиры: {peers} / Сиды: {seeds}")
                    self.active_session_prog.hide()
                elif state == "seeding":
                    self.lbl_active_meta.setStyleSheet(
                        "font-size: 11px; color: #34d399; border: none; background: transparent;"
                    )
                    up_spd = format_bytes(st.get("upload_rate", 0))
                    seeding_on = bool(self.backend.store.get_settings().get("seeding_enabled", False))
                    meta = (
                        f"Загружено 100%  •  Раздача ↑ {up_spd}/с  •  Пиры: {peers}"
                        if seeding_on
                        else "Загружено 100%  •  Готово к просмотру"
                    )
                    self.lbl_active_meta.setText(meta)
                    self.active_session_prog.setValue(100)
                    self.active_session_prog.show()
                else:
                    self.lbl_active_meta.setStyleSheet(
                        "font-size: 11px; color: #38bdf8; border: none; background: transparent;"
                    )
                    spd = format_bytes(st.get("download_rate", 0))
                    self.lbl_active_meta.setText(f"Торрент  •  Загружено {pct}%  •  ↓ {spd}/с  •  Пиры: {peers}")
                    self.active_session_prog.setValue(max(2, pct) if pct > 0 else 0)
                    self.active_session_prog.setVisible(pct > 0)
                self.active_session_card.show()
                return
        elif self._source_kind == "local" and self._local_path is not None:
            self.lbl_active_title.setText(self._local_path.name)
            pos_v = self.mpv.position
            dur_v = self.mpv.duration
            pos_t = format_time(pos_v)
            dur_t = format_time(dur_v)
            self.lbl_active_meta.setStyleSheet(
                "font-size: 11px; color: #38bdf8; border: none; background: transparent;"
            )
            self.lbl_active_meta.setText(f"Локальное видео  •  {pos_t} / {dur_t}")
            if dur_v > 0:
                pct = int(round(max(0.0, min(1.0, pos_v / dur_v)) * 100))
                self.active_session_prog.setValue(max(2, pct) if pct > 0 else 0)
                self.active_session_prog.setVisible(pct > 0)
            else:
                self.active_session_prog.hide()
            self.active_session_card.show()
            return
        self.active_session_prog.hide()
        self.active_session_card.hide()

    def _return_to_active_session(self) -> None:
        if not self._source_kind:
            return
        self._enter_player_mode()
        self.mpv.set_pause(False)

    def _stop_active_session(self, save_progress: bool = True) -> None:
        if save_progress:
            self._save_progress()
        self.mpv.stop_playback()
        if self._source_kind == "torrent":
            try:
                self.backend.call_async(self.backend.torrent.stop_active_torrent(), timeout=8.0)
            except Exception:
                pass
        self._source_kind = ""
        self._reset_playback_state()
        self.active_session_prog.hide()
        self.active_session_card.hide()
        self._refresh_history()

    def _set_buffer_text(self, text: str) -> None:
        self._osc_buffer_text = text or ""
        self._push_osc_state()

    def _show_resume_banner(self, target_sec: float) -> None:
        self._osc_resume_text = f"Продолжаем с {format_time(target_sec)}"
        self._resume_timer.start()
        self._push_osc_state()

    def _hide_resume_banner(self) -> None:
        self._resume_timer.stop()
        self._osc_resume_text = ""
        self._push_osc_state()

    def _push_osc_state(self, force: bool = False) -> None:
        """Отправляет актуальное состояние плеера и карту торрента в desktop/mpv_osc.lua."""
        if not self._mpv_started:
            return
        episodes_out: list[dict[str, Any]] = []
        for ep in self._episodes:
            pct = int(round((ep.get("progress") or 0) * 100))
            is_active = bool(ep.get("is_active"))
            if self._source_kind == "local":
                st_txt = "Сейчас" if is_active else "На диске"
            elif is_active:
                st_txt = f"Загружено {pct}%"
            elif ep.get("is_prefetching"):
                st_txt = f"Предзагрузка {pct}%"
            elif pct >= 100:
                st_txt = "Готово"
            else:
                st_txt = "В очереди"
            watch_txt = ""
            watch_pct = 0
            watch_done = False
            if self._source_kind == "torrent" and self._info_hash:
                ep_saved = self.backend.store.get_episode_progress(self._info_hash, int(ep["file_index"]))
                if ep_saved:
                    pos_v = ep_saved.get("position_sec")
                    dur_v = ep_saved.get("duration_sec")
                    if ep_saved.get("completed") or is_position_completed(pos_v, dur_v):
                        watch_txt = "просмотрено"
                        watch_done = True
                        watch_pct = 100
                    elif pos_v and float(pos_v) >= 5.0:
                        watch_txt = f"на {format_time(float(pos_v))}"
                        if dur_v and float(dur_v) > 0:
                            watch_pct = int(round(max(0.0, min(1.0, float(pos_v) / float(dur_v))) * 100))
            elif self._source_kind == "local" and ep.get("path"):
                l_saved = self.backend.store.get_progress(local_history_key(ep["path"]))
                if l_saved:
                    pos_v = l_saved.get("position_sec")
                    dur_v = l_saved.get("duration_sec")
                    if l_saved.get("completed") or is_position_completed(pos_v, dur_v):
                        watch_txt = "просмотрено"
                        watch_done = True
                        watch_pct = 100
                    elif pos_v and float(pos_v) >= 5.0:
                        watch_txt = f"на {format_time(float(pos_v))}"
                        if dur_v and float(dur_v) > 0:
                            watch_pct = int(round(max(0.0, min(1.0, float(pos_v) / float(dur_v))) * 100))
            episodes_out.append(
                {
                    "index": int(ep["index"]),
                    "name": str(ep["name"]),
                    "size_text": format_bytes(ep["size"]),
                    "status_text": st_txt,
                    "watch_text": watch_txt,
                    "watch_pct": watch_pct,
                    "watch_done": watch_done,
                    "progress_pct": pct,
                    "is_active": is_active,
                }
            )
        chapters_out = [
            {
                "start": float(ch.get("start", 0.0)),
                "end": float(ch.get("end", 0.0)),
                "title": str(ch.get("title") or ""),
            }
            for ch in self._chapters
        ]
        audio_out = [
            {"id": int(tr["id"]), "label": str(tr.get("label") or ""), "selected": bool(tr.get("selected"))}
            for tr in self._audio_tracks
        ]
        subs_out = [
            {"id": int(tr["id"]), "label": str(tr.get("label") or ""), "selected": bool(tr.get("selected"))}
            for tr in self._sub_tracks
        ]
        payload = {
            "title": self._osc_title,
            "source_kind": self._source_kind or "local",
            "speed_text": self._osc_speed_text,
            "peers_text": self._osc_peers_text,
            "prog_text": self._osc_prog_text,
            "hw_text": self._osc_hw_text,
            "downloaded_ranges": self._osc_ranges,
            "episodes": episodes_out,
            "chapters": chapters_out,
            "audio_tracks": audio_out,
            "sub_tracks": subs_out,
            "active_ep_index": -1 if self._active_episode_index is None else int(self._active_episode_index),
            "resume_text": self._osc_resume_text,
            "skip_label": self._osc_skip_label,
            "skip_to": self._osc_skip_to,
            "next_ep_text": self._osc_next_ep_text,
            "buffer_text": self._osc_buffer_text,
        }
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if not force and serialized == self._last_osc_json:
            return
        self._last_osc_json = serialized
        self.mpv.send_osc_state(payload)

    def _on_mpv_client_message(self, args: list[Any]) -> None:
        if len(args) < 2 or args[0] != "tvp-action":
            return
        action = str(args[1])
        if action == "go-home":
            self.go_home()
        elif action == "toggle-fullscreen":
            self.toggle_fullscreen()
        elif action == "exit-fullscreen":
            if self.isFullScreen():
                self.showNormal()
        elif action == "open-settings":
            self.open_settings()
        elif action == "seek" and len(args) >= 3:
            try:
                self.seek_absolute(float(args[2]), record_undo=True)
            except ValueError:
                pass
        elif action == "seek-rel" and len(args) >= 3:
            try:
                self.seek_relative(float(args[2]))
            except ValueError:
                pass
        elif action == "undo-seek":
            self.undo_seek()
        elif action == "next-ep":
            self._switch_episode_delta(1)
        elif action == "prev-ep":
            self._switch_episode_delta(-1)
        elif action == "prev-chapter":
            self.jump_chapter(-1)
        elif action == "next-chapter":
            self.jump_chapter(1)
        elif action == "pick-sub":
            self._pick_external_sub()
        elif action == "context-menu":
            self._show_video_context_menu()
        elif action == "sub-delay-delta" and len(args) >= 3:
            try:
                self._nudge_sub_delay(float(args[2]))
            except ValueError:
                pass
        elif action == "screenshot":
            self._take_screenshot()
        elif action == "media-info":
            self._show_media_info()
        elif action == "select-ep" and len(args) >= 3:
            try:
                self._select_episode(int(args[2]))
            except ValueError:
                pass
        elif action == "restart":
            self._on_restart_clicked()
        elif action == "dismiss-resume":
            self._hide_resume_banner()
        elif action == "skip":
            self._on_skip_clicked()
        elif action == "next-now":
            self._play_next_now()
        elif action == "next-cancel":
            self._cancel_next_ep()
        elif action == "audio-changed":
            target_tr = None
            if len(args) >= 3:
                try:
                    tid = int(args[2])
                    target_tr = next((tr for tr in self._audio_tracks if int(tr.get("id", -1)) == tid), None)
                except ValueError:
                    target_tr = None
            if target_tr is None:
                target_tr = next((tr for tr in self._audio_tracks if tr.get("selected")), None)
            if target_tr is not None:
                self._audio_wish = describe_track(target_tr, self._audio_tracks)
                self._save_progress()
        elif action == "sub-changed":
            if len(args) >= 3 and str(args[2]) == "no":
                self._sub_wish = "no"
                self._save_progress()
            else:
                target_tr = None
                if len(args) >= 3:
                    try:
                        tid = int(args[2])
                        target_tr = next((tr for tr in self._sub_tracks if int(tr.get("id", -1)) == tid), None)
                    except ValueError:
                        target_tr = None
                if target_tr is None:
                    target_tr = next((tr for tr in self._sub_tracks if tr.get("selected")), None)
                self._sub_wish = describe_track(target_tr, self._sub_tracks) if target_tr else "no"
                self._save_progress()
        elif action == "toggle-subs":
            self._toggle_subtitles_smart()
        elif action == "osc-visible" and len(args) >= 3:
            if str(args[2]) == "0" and self._mode == "player":
                self.video_surface.setCursor(Qt.CursorShape.BlankCursor)
            else:
                self.video_surface.unsetCursor()

    def _cached_path_size_bytes(self, path: Path, ttl_sec: float = 15.0) -> int:
        norm = os.path.normcase(str(path))
        now = time.monotonic()
        cached = self._disk_size_cache.get(norm)
        if cached is not None and (now - cached[0]) < ttl_sec:
            return cached[1]
        sz = _path_size_bytes(path)
        self._disk_size_cache[norm] = (now, sz)
        return sz

    def _on_history_filter_chip(self, filter_kind: str, checked: bool) -> None:
        if checked and self._history_filter_kind != filter_kind:
            self._history_filter_kind = filter_kind
            self._refresh_history()

    def _on_history_filter_changed(self, text: str) -> None:
        self._history_search_query = (text or "").strip().lower()
        self._refresh_history()

    def _refresh_history(self) -> None:
        self.history_list.clear()
        raw_entries: list[dict[str, Any]] = []
        local_groups: dict[str, list[dict[str, Any]]] = {}
        for item in self.backend.store.get_history():
            kind = str(item.get("source_kind") or "")
            src = str(item.get("magnet_or_source") or "")
            ih = str(item.get("info_hash") or "")
            resolved_torrent: Path | None = None
            if not kind:
                if ih.lower().startswith("local:"):
                    kind = "local"
                elif src.lower().startswith("magnet:"):
                    kind = "magnet"
                elif item.get("torrent_file_path") or src.lower().endswith(".torrent"):
                    kind = "torrent_file"

            if kind == "magnet":
                if not src:
                    continue
            elif kind == "torrent_file":
                resolved_torrent = self.backend.store.resolve_torrent_copy(item)
                if resolved_torrent is None:
                    continue
            elif kind == "local":
                if not src or not Path(src).is_file():
                    continue
            else:
                continue

            raw_title = str(item.get("name") or ih)
            display_title = raw_title
            if kind == "local" and Path(raw_title).suffix.lower() in VIDEO_EXTS:
                display_title = Path(raw_title).stem

            ep_name = str(item["episode_name"]) if item.get("episode_name") and kind != "local" else ""
            pos_val = item.get("position_sec")
            dur_val = item.get("duration_sec")
            is_done = bool(item.get("completed") or is_position_completed(pos_val, dur_val))
            has_resume = bool((not is_done) and pos_val and float(pos_val) >= 5.0)
            progress_pct = 0
            if is_done:
                pos_txt = ""
            elif has_resume:
                p_f = float(pos_val)
                if dur_val and float(dur_val) > 0:
                    d_f = float(dur_val)
                    pos_txt = f"{format_time(p_f)} / {format_time(d_f)}"
                    progress_pct = int(round(max(0.0, min(1.0, p_f / d_f)) * 100))
                else:
                    pos_txt = format_time(p_f)
            else:
                pos_txt = "Начало"

            disk_size_bytes = 0
            managed_p_str = item.get("managed_path")
            if kind in ("magnet", "torrent_file") and managed_p_str:
                mp = Path(str(managed_p_str))
                if mp.exists():
                    disk_size_bytes = self._cached_path_size_bytes(mp)

            sub_parts = [p for p in (ep_name, pos_txt) if p]
            if disk_size_bytes > 0:
                sub_parts.append(format_bytes(disk_size_bytes))
            subtitle = "  •  ".join(sub_parts)
            ent = {
                "item": item,
                "kind": kind,
                "raw_title": raw_title,
                "display_title": display_title,
                "pos_txt": pos_txt,
                "subtitle": subtitle,
                "is_done": is_done,
                "has_resume": has_resume,
                "progress_pct": progress_pct,
                "resolved_torrent": resolved_torrent,
                "disk_size_bytes": disk_size_bytes,
                "grouped_local_keys": None,
                "grouped_local_folder": "",
            }
            if kind == "local":
                folder_key = os.path.normcase(str(Path(src).parent.resolve()))
                local_groups.setdefault(folder_key, []).append(ent)
            else:
                raw_entries.append(ent)

        # Группировка локальных сериалов: >= 2 файла из одной папки -> одна карточка
        entries: list[dict[str, Any]] = list(raw_entries)
        for group_items in local_groups.values():
            if len(group_items) == 1:
                entries.append(group_items[0])
                continue
            group_items.sort(key=lambda e: float(e["item"].get("updated_at") or 0), reverse=True)
            latest = dict(group_items[0])
            folder_path = Path(str(latest["item"]["magnet_or_source"])).parent.resolve()
            ep_stem = latest["display_title"]
            latest["display_title"] = folder_path.name or ep_stem
            latest["raw_title"] = str(folder_path)
            sub_parts = [ep_stem]
            if latest["pos_txt"]:
                sub_parts.append(latest["pos_txt"])
            sub_parts.append(f"{len(group_items)} сер.")
            latest["subtitle"] = "  •  ".join(sub_parts)
            latest["grouped_local_keys"] = [str(e["item"].get("info_hash") or "") for e in group_items if e["item"].get("info_hash")]
            latest["grouped_local_folder"] = str(folder_path)
            entries.append(latest)

        # Незавершённые записи показываем выше просмотренных
        entries.sort(key=lambda e: (1 if e["is_done"] else 0, -float(e["item"].get("updated_at") or 0)))

        total_count = len(entries)
        filter_kind = self._history_filter_kind
        query = self._history_search_query
        filter_active = (filter_kind != "all") or bool(query)

        filtered: list[dict[str, Any]] = []
        for ent in entries:
            if filter_kind == "torrents" and ent["kind"] not in ("magnet", "torrent_file"):
                continue
            if filter_kind == "local" and ent["kind"] != "local":
                continue
            if filter_kind == "unfinished" and ent["is_done"]:
                continue
            if query:
                hay = f"{ent['display_title']} {ent['raw_title']} {ent['subtitle']}".lower()
                if query not in hay:
                    continue
            filtered.append(ent)

        for ent in filtered:
            item = ent["item"]
            kind = ent["kind"]
            display_title = ent["display_title"]
            subtitle = ent["subtitle"]
            is_done = ent["is_done"]
            progress_pct = ent["progress_pct"]
            plain_label = f"{display_title} — {subtitle}" if subtitle else display_title

            li = QListWidgetItem(plain_label)
            li.setSizeHint(QSize(0, 68 if (not is_done and progress_pct > 0) else 62))
            payload = dict(item)
            payload["_resolved_kind"] = kind
            payload["_is_done"] = is_done
            payload["_has_resume"] = ent["has_resume"]
            payload["_disk_size_bytes"] = ent["disk_size_bytes"]
            if ent["grouped_local_keys"]:
                payload["_grouped_local_keys"] = ent["grouped_local_keys"]
                payload["_grouped_local_folder"] = ent["grouped_local_folder"]
            if ent["resolved_torrent"] is not None:
                payload["_resolved_torrent_path"] = str(ent["resolved_torrent"])
            li.setData(Qt.ItemDataRole.UserRole, payload)
            self.history_list.addItem(li)

            card = HistoryItemWidget(
                kind=kind,
                title=display_title,
                subtitle=subtitle,
                progress_pct=progress_pct,
                is_completed=is_done,
                tooltip_title=ent["raw_title"],
                on_select=lambda _li=li: self.history_list.setCurrentItem(_li),
                on_open=lambda _li=li: self._on_history_clicked(_li),
                on_menu=lambda gpos, _li=li: self._open_history_menu(_li, gpos),
            )
            self.history_list.setItemWidget(li, card)

        if hasattr(self, "history_section"):
            self.history_section.setVisible(total_count > 0)
        if hasattr(self, "history_empty_card"):
            self.history_empty_card.setVisible(total_count == 0)
        if hasattr(self, "history_filter_bar"):
            self.history_filter_bar.setVisible(total_count >= 5 or filter_active)
        no_matches = (total_count > 0) and (len(filtered) == 0)
        if hasattr(self, "history_no_matches_lbl"):
            self.history_no_matches_lbl.setVisible(no_matches)
        if hasattr(self, "history_list"):
            self.history_list.setVisible(not no_matches)
        if hasattr(self, "history_count_lbl"):
            if filter_active and len(filtered) != total_count:
                self.history_count_lbl.setText(f"{len(filtered)} / {total_count}")
            else:
                self.history_count_lbl.setText(str(total_count))

    def _on_history_clicked(
        self,
        item: QListWidgetItem,
        force_picker: bool = False,
        start_from_zero: bool = False,
    ) -> None:
        data = item.data(Qt.ItemDataRole.UserRole)
        if not data:
            return
        kind = data.get("_resolved_kind")
        ep_fi = data.get("episode_file_index")
        pref_fi = None if force_picker else (int(ep_fi) if ep_fi is not None else None)
        if kind == "magnet" and data.get("magnet_or_source"):
            self.open_magnet(
                data["magnet_or_source"],
                pref_fi,
                force_picker=force_picker,
                start_from_zero=start_from_zero,
            )
        elif kind == "torrent_file":
            tpath = data.get("_resolved_torrent_path")
            if tpath and Path(tpath).is_file():
                self.open_torrent_file(
                    Path(tpath),
                    preferred_file_index=pref_fi,
                    force_picker=force_picker,
                    start_from_zero=start_from_zero,
                )
            else:
                QMessageBox.warning(self, "Файл не найден", "Сохранённый .torrent-файл не найден.")
        elif kind == "local" and data.get("magnet_or_source"):
            lpath = Path(data["magnet_or_source"])
            if lpath.is_file():
                self.open_local_video(lpath, start_from_zero=start_from_zero)
            else:
                QMessageBox.warning(self, "Файл не найден", f"Видеофайл не найден:\n{lpath}")

    def _clear_history_item_files_only(self, data: dict[str, Any]) -> None:
        ih = str(data.get("info_hash") or "")
        managed_p_str = data.get("managed_path") or (self.backend.store.get_progress(ih) or {}).get("managed_path")
        if not ih or not managed_p_str:
            return
        managed_p = Path(str(managed_p_str))
        sz = self._cached_path_size_bytes(managed_p, ttl_sec=0.0)
        title = str(data.get("name") or ih)
        size_note = f" ({format_bytes(sz)})" if sz > 0 else ""
        ans = QMessageBox.question(
            self,
            "Очистка файлов раздачи",
            f"Удалить файлы «{title}» с диска{size_note}, сохранив историю и прогресс просмотра?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        is_active = bool(self._source_kind == "torrent" and self._info_hash and self._info_hash.lower() == ih.lower())
        if is_active:
            self._stop_active_session(save_progress=True)
        allowed = [
            self.backend.store.get_download_dir().resolve(),
            self.backend.store.default_download_dir.resolve(),
        ]
        delete_managed_path(managed_p, allowed)
        self.backend.store.clear_managed_path(ih)
        self._disk_size_cache.pop(os.path.normcase(str(managed_p)), None)
        self._refresh_history()
        self._refresh_active_session_banner()
        self._refresh_start_footer()

    def _pick_local_series_episode(self, folder_str: str) -> None:
        folder = Path(folder_str)
        if not folder.is_dir():
            return
        siblings = self._scan_folder_videos(folder)
        if not siblings:
            return
        episodes_meta = [
            {
                "index": idx,
                "file_index": idx,
                "name": fp.name,
                "rel_path": fp.name,
                "path": str(fp),
                "size": int(fp.stat().st_size) if fp.is_file() else 0,
            }
            for idx, fp in enumerate(siblings)
        ]
        dlg = EpisodePickerDialog(
            title=folder.name,
            episodes=episodes_meta,
            store=None,
            info_hash=None,
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            ep_idx = dlg.selected_episode_index()
            if ep_idx is not None and 0 <= ep_idx < len(siblings):
                self.open_local_video(siblings[ep_idx])

    def _remove_history_item(self, data: dict[str, Any], delete_files: bool = False) -> None:
        ih = str(data.get("info_hash") or "")
        if not ih:
            return
        grouped_keys = [str(k) for k in (data.get("_grouped_local_keys") or []) if k]
        keys_to_remove = grouped_keys if grouped_keys else [ih]
        is_active = bool(
            (self._source_kind == "torrent" and self._info_hash and self._info_hash.lower() == ih.lower())
            or (self._source_kind == "local" and self._source_key and self._source_key.lower() in {k.lower() for k in keys_to_remove})
        )
        if delete_files:
            managed_p_str = data.get("managed_path") or (self.backend.store.get_progress(ih) or {}).get("managed_path")
            sz = _path_size_bytes(Path(managed_p_str)) if managed_p_str else 0
            title = str(data.get("name") or ih)
            size_note = f" ({format_bytes(sz)})" if sz > 0 else ""
            ans = QMessageBox.question(
                self,
                "Удаление файлов",
                f"Удалить «{title}» из истории и стереть загруженные файлы с диска{size_note}?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        if is_active:
            self._stop_active_session(save_progress=False)
        removed = None
        for rem_key in keys_to_remove:
            r = self.backend.store.remove_history_entry(rem_key)
            if r is not None:
                removed = r
        removed = removed or data
        if delete_files:
            managed_p = removed.get("managed_path")
            if managed_p:
                allowed = [
                    self.backend.store.get_download_dir().resolve(),
                    self.backend.store.default_download_dir.resolve(),
                ]
                delete_managed_path(Path(managed_p), allowed)
                self._disk_size_cache.pop(os.path.normcase(str(managed_p)), None)
        self._refresh_history()
        self._refresh_active_session_banner()
        self._refresh_start_footer()

    def _open_history_menu(self, item: QListWidgetItem, global_pos: QPoint) -> None:
        data = item.data(Qt.ItemDataRole.UserRole) or {}
        ih = str(data.get("info_hash") or "")
        kind = data.get("_resolved_kind")
        is_done = bool(data.get("_is_done"))
        has_resume = bool(data.get("_has_resume"))
        disk_sz = int(data.get("_disk_size_bytes") or 0)
        grouped_folder = str(data.get("_grouped_local_folder") or "")
        menu = QMenu(self)
        menu.setStyleSheet(MENU_QSS)
        act_open = menu.addAction("Продолжить" if has_resume else "Открыть")
        act_restart = menu.addAction("Смотреть сначала") if (has_resume or is_done) else None
        act_pick_ep = menu.addAction("Выбрать серию…") if (kind in ("magnet", "torrent_file") or bool(grouped_folder)) else None
        act_reveal = menu.addAction("Показать в Проводнике")
        menu.addSeparator()
        act_clear_files = (
            menu.addAction("Очистить файлы с диска (сохранить историю)")
            if (kind in ("magnet", "torrent_file") and disk_sz > 0 and data.get("managed_path"))
            else None
        )
        act_remove = menu.addAction("Удалить из истории")
        act_remove_files = menu.addAction("Удалить из истории и с диска") if kind in ("magnet", "torrent_file") else None

        chosen = menu.exec(global_pos)
        if chosen is act_open:
            self._on_history_clicked(item)
        elif act_restart is not None and chosen is act_restart:
            self._on_history_clicked(item, start_from_zero=True)
        elif act_pick_ep is not None and chosen is act_pick_ep:
            if grouped_folder:
                self._pick_local_series_episode(grouped_folder)
            else:
                self._on_history_clicked(item, force_picker=True)
        elif chosen is act_reveal:
            target_p = None
            if kind == "local" and data.get("magnet_or_source"):
                target_p = Path(data["magnet_or_source"])
            elif data.get("managed_path"):
                target_p = Path(data["managed_path"])
            elif data.get("_resolved_torrent_path"):
                target_p = Path(data["_resolved_torrent_path"])
            if target_p and target_p.exists():
                _reveal_in_explorer(target_p)
        elif act_clear_files is not None and chosen is act_clear_files and ih:
            self._clear_history_item_files_only(data)
        elif chosen is act_remove and ih:
            self._remove_history_item(data, delete_files=False)
        elif act_remove_files is not None and chosen is act_remove_files and ih:
            self._remove_history_item(data, delete_files=True)

    def _on_history_context_menu(self, pos: QPoint) -> None:
        item = self.history_list.itemAt(pos)
        if item is None:
            return
        self._open_history_menu(item, self.history_list.mapToGlobal(pos))

    # --- Опрос торрента ---

    def _poll_torrent_status(self) -> None:
        if self._mode == "start":
            if self._pending_magnet_pick is not None:
                st = self.backend.call_sync(self.backend.torrent.get_status)
                if st.get("state") == "error" or st.get("error"):
                    err_msg = st.get("error") or "Не удалось получить метаданные"
                    self._cancel_pending_magnet_pick(stop_torrent=True)
                    self._show_open_error(str(err_msg), inline=True)
                elif st.get("has_metadata"):
                    self._finish_pending_magnet_pick(st)
                else:
                    self.lbl_magnet_wait_meta.setText(
                        f"Пиры: {st.get('num_peers', 0)} / Сиды: {st.get('num_seeds', 0)}"
                    )
                return
            self._refresh_active_session_banner()
            return
        if self._mode != "player" or self._source_kind != "torrent":
            return
        st = self.backend.call_sync(self.backend.torrent.get_status)
        if st.get("state") == "idle":
            return

        self._osc_speed_text = f"↓ {format_bytes(st.get('download_rate', 0))}/с"
        self._osc_peers_text = f"Пиры: {st.get('num_peers', 0)} / Сиды: {st.get('num_seeds', 0)}"
        self._osc_prog_text = f"{int(round((st.get('file_progress') or 0) * 100))}%"

        if self._is_buffering:
            self._set_buffer_text(
                f"Буферизация видео...  {self._osc_speed_text}  •  {self._osc_peers_text}"
            )

        if not st.get("has_metadata"):
            self._set_buffer_text(
                f"Поиск пиров и метаданных...  (Пиры: {st.get('num_peers', 0)}, Сиды: {st.get('num_seeds', 0)})"
            )
            return

        self._episodes = st.get("episodes") or []
        ep_idx = st.get("active_episode_index")
        ranges = st.get("downloaded_ranges") or []
        if st.get("active_file_index") is not None and self.mpv.duration > 0:
            ranges = self.backend.call_sync(
                self.backend.torrent.ranges_to_time,
                int(st["active_file_index"]),
                ranges,
                self.mpv.duration,
            )
        self._osc_ranges = ranges

        ih = st.get("info_hash")
        f_idx = st.get("active_file_index")
        if not ih or f_idx is None:
            self._push_osc_state()
            return

        ep_name = ""
        for ep in self._episodes:
            if ep["file_index"] == f_idx:
                ep_name = ep["name"]
                break
        self._osc_title = f"{st.get('name', '')}  •  {ep_name}" if ep_name else st.get("name", "")

        load_key = f"{ih}:{f_idx}"
        if load_key != self._last_loaded_key:
            self._info_hash = ih
            self._active_episode_index = ep_idx
            self._active_file_index = f_idx
            self._last_loaded_key = load_key
            self._source_key = load_key
            self._file_loaded_for_key = ""
            self._audio_wish_applied_key = ""
            self._sub_wish_applied_key = ""
            self._skip_dismissed_idx = -1
            self._osc_skip_idx = -1

            saved = self.backend.store.get_progress(ih)
            if saved:
                if self._audio_wish is None and saved.get("audio_wish"):
                    self._audio_wish = saved.get("audio_wish")
                if self._sub_wish is None and saved.get("sub_wish"):
                    self._sub_wish = saved.get("sub_wish")

            saved_ep = self.backend.store.get_episode_progress(ih, int(f_idx))
            resume_sec = 0.0
            if self._force_start_from_zero:
                self._force_start_from_zero = False
            elif saved_ep:
                resume_sec = compute_resume_position(
                    saved_ep.get("position_sec"),
                    saved_ep.get("duration_sec"),
                    bool(saved_ep.get("completed", False)),
                )

            if resume_sec > 0 and saved_ep and saved_ep.get("duration_sec"):
                saved_dur = float(saved_ep["duration_sec"])
                if saved_dur > 0:
                    ratio = min(0.995, resume_sec / saved_dur)
                    self.backend.call_sync(self.backend.torrent.seek_to_ratio, int(f_idx), ratio)
                    self.backend.call_sync(self.backend.torrent.set_pending_seek_time, int(f_idx), resume_sec)

            self._pending_resume_sec = resume_sec if resume_sec > 0 else None
            self._resume_fallback_tried = False
            self._episode_completed = False

            url = self.backend.raw_stream_url(ih, int(f_idx), ep_name)
            if resume_sec > 0:
                self._set_buffer_text(
                    f"Возобновление с {format_time(resume_sec)}...  ↓ {format_bytes(st.get('download_rate', 0))}/с"
                )
            else:
                self._set_buffer_text(
                    f"Буферизация начала серии...  ↓ {format_bytes(st.get('download_rate', 0))}/с"
                )
            self._file_loaded_for_key = ""
            self._audio_wish_applied_key = ""
            self._sub_wish_applied_key = ""
            self._current_media_url = url
            self.mpv.load_url(url, start_sec=resume_sec)

            if resume_sec > 0:
                self._show_resume_banner(resume_sec)
            else:
                self._hide_resume_banner()

            self._schedule_torrent_subtitles(ih, int(f_idx))
        else:
            self._push_osc_state()

    def _cleanup_old_temp_subs(self) -> None:
        if not self._temp_subs_dir.is_dir():
            return
        cutoff = time.time() - 24 * 3600
        try:
            for entry in self._temp_subs_dir.iterdir():
                if entry.is_file() and entry.stat().st_mtime < cutoff:
                    entry.unlink(missing_ok=True)
        except OSError:
            pass

    def _on_subtitle_downloaded(self, expected_key: str, file_path: str, title: str) -> None:
        if expected_key != self._source_key:
            return
        if isinstance(self._sub_wish, dict) and self._sub_wish_applied_key == expected_key:
            self._sub_wish_applied_key = ""
        self.mpv.add_subtitle(file_path, title=title, select=False)

    def _schedule_torrent_subtitles(self, info_hash: str, file_index: int) -> None:
        ep = self.backend.call_sync(self.backend.torrent.get_active_episode)
        if not ep or int(ep["file_index"]) != file_index:
            return
        expected_key = f"{info_hash}:{file_index}"
        subs = list(ep.get("subtitles") or [])
        for sub in subs:
            sub_fi = int(sub["file_index"])
            key = (info_hash, sub_fi)
            if key in self._attached_torrent_subs:
                continue
            self._attached_torrent_subs.add(key)

            def _fetch_sub(fi: int = sub_fi, name: str = sub["name"], exp_key: str = expected_key) -> None:
                try:
                    out = self.backend.call_async(
                        self.backend.torrent.materialize_subtitle_utf8(fi, self._temp_subs_dir),
                        timeout=60.0,
                    )
                    self.subtitleDownloaded.emit(exp_key, str(out), name)
                except Exception as exc:
                    logger.debug("Не удалось подключить субтитры %s: %s", name, exc)

            threading.Thread(target=_fetch_sub, daemon=True).start()

    # --- Сигналы mpv ---

    def _on_file_loaded(self) -> None:
        self._file_loaded_for_key = self._source_key
        self._set_buffer_text("")
        self.mpv.send_osc_command("show")
        self._apply_track_wishes()
        if self._source_kind == "torrent" and self._active_file_index is not None:
            fi = int(self._active_file_index)

            def _build_index() -> None:
                try:
                    self.backend.call_async(self.backend.torrent.ensure_time_index(fi), timeout=120.0)
                except Exception as exc:
                    logger.debug("Индекс Cues не построен: %s", exc)

            threading.Thread(target=_build_index, daemon=True).start()

    def _prioritize_time(self, target_sec: float, duration: float | None = None) -> None:
        if self._source_kind != "torrent" or self._active_file_index is None:
            return
        fi = int(self._active_file_index)
        if target_sec <= 0.5:
            self.backend.call_sync(self.backend.torrent.seek_to_ratio, fi, 0.0)
            return
        if self.backend.call_sync(self.backend.torrent.seek_to_time, fi, target_sec):
            return
        dur = duration if duration and duration > 0 else self.mpv.duration
        if dur and dur > 0:
            self.backend.call_sync(self.backend.torrent.seek_to_ratio, fi, min(0.995, target_sec / dur))

    def _on_position(self, pos: float) -> None:
        if self._pending_resume_sec is not None:
            target = self._pending_resume_sec
            if self.mpv.duration > 0 and is_position_completed(target, self.mpv.duration):
                self._pending_resume_sec = None
                self._hide_resume_banner()
                self.mpv.seek(0.0, preview=False)
            elif pos >= max(0.0, target - 3.0):
                self._pending_resume_sec = None
            elif not self._resume_fallback_tried and self.mpv.duration > 0 and pos > 0.0:
                self._resume_fallback_tried = True
                self._prioritize_time(target)
                self.mpv.seek(target, preview=False)
        elif self.mpv.duration > 0:
            self._episode_completed = is_position_completed(pos, self.mpv.duration)
        self._update_active_chapter_and_skip(pos)

    def _on_duration(self, dur: float) -> None:
        aniskip_on = bool(self.backend.store.get_settings().get("aniskip_enabled", False))
        if (
            aniskip_on
            and dur > 60
            and not self._chapters
            and self._source_key
            and self._source_key not in self._aniskip_queried_for
        ):
            self._aniskip_queried_for.add(self._source_key)
            fname = self._osc_title.split("•")[-1].strip() or (self._local_path.name if self._local_path else "")
            skey = self._source_key

            def _worker() -> None:
                found = lookup_external_skip_segments(fname, dur)
                if found:
                    self.externalSkipReady.emit(skey, found)

            threading.Thread(target=_worker, daemon=True).start()

    def _apply_external_skip_segments(self, source_key: str, chapters: list[dict[str, Any]]) -> None:
        if source_key == self._source_key and not self._chapters and chapters:
            self._chapters = chapters
            self._push_osc_state()

    def _show_osd(self, text: str) -> None:
        if self._mode != "player":
            return
        self.mpv.show_osd_text(text)

    def _on_pause_changed(self, paused: bool) -> None:
        _set_prevent_sleep(self._mode == "player" and not paused)

    def _on_buffering(self, buffering: bool) -> None:
        self._is_buffering = bool(buffering)
        if buffering:
            if self._source_kind == "torrent" and self._osc_speed_text:
                self._set_buffer_text(
                    f"Буферизация видео...  {self._osc_speed_text}  •  {self._osc_peers_text}"
                )
            else:
                self._set_buffer_text("Буферизация видео...")
        else:
            self._set_buffer_text("")

    def _on_hwdec_changed(self, hwdec: str) -> None:
        self._osc_hw_text = f"HW: {hwdec}" if (hwdec and hwdec != "no") else ""
        self._push_osc_state()

    def _on_volume_changed(self, vol: float, muted: bool) -> None:
        self._saved_volume = float(vol)
        self._saved_muted = bool(muted)
        state_pair = (int(round(vol)), bool(muted))
        if self._last_saved_vol_state != state_pair:
            self._last_saved_vol_state = state_pair
            self._vol_save_timer.start()

    def _flush_volume_settings(self) -> None:
        self.backend.store.update_settings(volume=self._saved_volume, muted=self._saved_muted)

    def _apply_track_wishes(self) -> None:
        if not self._source_key or self._file_loaded_for_key != self._source_key:
            return
        settings = self.backend.store.get_settings()
        if self._audio_wish_applied_key != self._source_key and self._audio_tracks:
            self._audio_wish_applied_key = self._source_key
            if self._audio_wish:
                best_a = match_track(self._audio_tracks, self._audio_wish)
                if best_a and not best_a.get("selected"):
                    self.mpv.set_audio(best_a["id"])
            else:
                pref_a = [c.strip() for c in re.split(r"[,;\s]+", str(settings.get("preferred_audio_langs") or "")) if c.strip()]
                for code in pref_a:
                    cand_a = match_track(self._audio_tracks, {"lang": code})
                    if cand_a is not None:
                        if not cand_a.get("selected"):
                            self.mpv.set_audio(cand_a["id"])
                        break
        if self._sub_wish_applied_key != self._source_key:
            if self._sub_wish == "no":
                self._sub_wish_applied_key = self._source_key
                self.mpv.set_subtitle("no")
            elif isinstance(self._sub_wish, dict) and self._sub_tracks:
                best_s = match_track(self._sub_tracks, self._sub_wish)
                if best_s:
                    self._sub_wish_applied_key = self._source_key
                    if not best_s.get("selected"):
                        self.mpv.set_subtitle(best_s["id"])
            elif self._sub_wish is None and self._sub_tracks:
                pref_s = [c.strip() for c in re.split(r"[,;\s]+", str(settings.get("preferred_sub_langs") or "")) if c.strip()]
                if pref_s:
                    self._sub_wish_applied_key = self._source_key
                    for code in pref_s:
                        cand_s = match_track(self._sub_tracks, {"lang": code, "forced": False})
                        if cand_s is None:
                            cand_s = match_track(self._sub_tracks, {"lang": code})
                        if cand_s is not None:
                            if not cand_s.get("selected"):
                                self.mpv.set_subtitle(cand_s["id"])
                            break

    def _on_tracks_changed(self, audio: list[dict[str, Any]], subs: list[dict[str, Any]]) -> None:
        self._audio_tracks = audio
        self._sub_tracks = subs
        self._apply_track_wishes()
        self._push_osc_state()

    def _on_chapters_changed(self, chapters: list[dict[str, Any]]) -> None:
        self._chapters = chapters
        self._push_osc_state()

    def _on_eof(self) -> None:
        self._pending_resume_sec = None
        self._episode_completed = True
        self._save_progress(force_completed=True)
        if self._active_episode_index is not None and self._active_episode_index + 1 < len(self._episodes):
            self._start_next_ep_countdown()

    def _on_mpv_error(self, msg: str) -> None:
        self._set_buffer_text(f"Ошибка: {msg}")

    # --- Главы, пропуск заставки, UndoSeek ---

    def _chapter_at(self, pos: float) -> tuple[int, dict[str, Any] | None]:
        for i, ch in enumerate(self._chapters):
            if ch["start"] <= pos < ch["end"]:
                return i, ch
        if self._chapters and pos >= self._chapters[-1]["start"]:
            return len(self._chapters) - 1, self._chapters[-1]
        return -1, None

    def _update_active_chapter_and_skip(self, pos: float) -> None:
        idx, ch = self._chapter_at(pos)
        if (
            ch
            and ch.get("skip_type")
            and idx != self._skip_dismissed_idx
            and ch["start"] <= pos < max(ch["start"], ch["end"] - 0.5)
            and not self._osc_next_ep_text
        ):
            new_label = (ch.get("skip_label") or "Пропустить").replace("→", "").strip()
            new_to = float(ch["end"])
            new_idx = idx
        else:
            new_label = ""
            new_to = 0.0
            new_idx = -1
        self._osc_skip_idx = new_idx
        if new_label != self._osc_skip_label or abs(new_to - self._osc_skip_to) > 0.01:
            self._osc_skip_label = new_label
            self._osc_skip_to = new_to
            self._push_osc_state()

    def _on_skip_clicked(self) -> None:
        skip_to = float(self._osc_skip_to or 0.0)
        self._skip_dismissed_idx = int(self._osc_skip_idx)
        self._osc_skip_label = ""
        self._osc_skip_to = 0.0
        self._osc_skip_idx = -1
        self._push_osc_state()
        if skip_to > 0:
            self.seek_absolute(skip_to, record_undo=True)

    def _on_restart_clicked(self) -> None:
        self._hide_resume_banner()
        self._pending_resume_sec = None
        self._episode_completed = False
        self._save_progress(override_position=0.0, force_completed=False)
        if self._file_loaded_for_key != self._source_key and self._current_media_url:
            if self._source_kind == "torrent":
                self._prioritize_time(0.0)
            self._file_loaded_for_key = ""
            self._audio_wish_applied_key = ""
            self._sub_wish_applied_key = ""
            self.mpv.load_url(self._current_media_url, start_sec=0.0)
            return
        self.seek_absolute(0.0, record_undo=True)

    def seek_absolute(self, target_sec: float, record_undo: bool = True) -> None:
        self._pending_resume_sec = None
        if self.mpv.duration > 0:
            self._episode_completed = is_position_completed(target_sec, self.mpv.duration)
        if record_undo and self._source_key:
            self.undo_stack.push(self._source_key, self.mpv.position)
        if self._info_hash:
            self._prioritize_time(target_sec)
        self.mpv.seek(target_sec, preview=False)

    def seek_relative(self, delta_sec: float) -> None:
        self.seek_absolute(self.mpv.position + delta_sec, record_undo=True)
        sign = "+" if delta_sec > 0 else ""
        self._show_osd(f"{sign}{int(round(delta_sec))} с")

    def undo_seek(self) -> None:
        prev = self.undo_stack.pop(self._source_key)
        if prev is not None:
            self.seek_absolute(prev, record_undo=False)
            self._show_osd(f"Отмена перемотки  •  {format_time(prev)}")

    def jump_chapter(self, delta: int) -> None:
        if not self._chapters:
            return
        idx, ch = self._chapter_at(self.mpv.position)
        if idx < 0:
            idx = 0
        if delta < 0 and ch and (self.mpv.position - ch["start"]) > 3.0:
            self.seek_absolute(ch["start"], record_undo=True)
            return
        target = max(0, min(len(self._chapters) - 1, idx + delta))
        self.seek_absolute(self._chapters[target]["start"], record_undo=True)

    def nudge_volume(self, delta: int) -> None:
        new_vol = max(0.0, min(130.0, self.mpv.volume + delta))
        self.mpv.set_volume(new_vol)
        self._show_osd("Без звука" if new_vol <= 0 else f"Громкость {int(round(new_vol))}%")

    def _choose_audio(self, track: dict[str, Any]) -> None:
        self._audio_wish = describe_track(track, self._audio_tracks)
        self.mpv.set_audio(track["id"])
        self._save_progress()

    def _choose_subs_off(self) -> None:
        self._sub_wish = "no"
        self.mpv.set_subtitle("no")
        self._save_progress()

    def _choose_sub(self, track: dict[str, Any]) -> None:
        self._sub_wish = describe_track(track, self._sub_tracks)
        self.mpv.set_subtitle(track["id"])
        self._save_progress()

    def _pick_external_sub(self) -> None:
        exts = " ".join(f"*{e}" for e in sorted(SUB_EXTS))
        path, _ = QFileDialog.getOpenFileName(
            self, "Загрузить субтитры", self._get_last_open_dir(), f"Субтитры ({exts})"
        )
        if path:
            self._remember_open_dir(path)
            self.mpv.add_subtitle(path, title=Path(path).name, select=True)

    def _toggle_subtitles_smart(self) -> None:
        if any(t.get("selected") for t in self._sub_tracks):
            self._choose_subs_off()
            self._show_osd("Субтитры выключены")
            return
        if not self._sub_tracks:
            self._show_osd("Субтитров нет")
            return
        chosen = None
        if isinstance(self._sub_wish, dict):
            chosen = match_track(self._sub_tracks, self._sub_wish)
        if chosen is None:
            for code in ("ru", "uk", "en"):
                chosen = match_track(self._sub_tracks, {"lang": code, "forced": False})
                if chosen is not None:
                    break
        if chosen is None:
            chosen = self._sub_tracks[0]
        self._choose_sub(chosen)
        self._show_osd(f"Субтитры: {chosen['label']}")

    def _nudge_sub_delay(self, delta: float) -> None:
        self._sub_delay_sec = round(self._sub_delay_sec + delta, 2)
        self.mpv.set_sub_delay(self._sub_delay_sec)
        sign = "+" if self._sub_delay_sec > 0 else ""
        self._show_osd(f"Сдвиг субтитров: {sign}{self._sub_delay_sec:.1f} с")

    def _toggle_loudnorm(self) -> None:
        nxt = not self.mpv.is_loudnorm_enabled()
        self.mpv.set_loudnorm(nxt)
        self._show_osd("Выравнивание громкости: вкл" if nxt else "Выравнивание громкости: выкл")

    def _toggle_always_on_top(self) -> None:
        self._always_on_top = not self._always_on_top
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, self._always_on_top)
        self.show()
        self._show_osd("Поверх всех окон: вкл" if self._always_on_top else "Поверх всех окон: выкл")

    def _take_screenshot(self) -> None:
        if self._mode != "player":
            return
        pics_dir = Path.home() / "Pictures" / "PlayTorr"
        try:
            pics_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pics_dir = self.backend.store.data_dir / "screenshots"
            pics_dir.mkdir(parents=True, exist_ok=True)
        out_path = pics_dir / f"playtorr_{time.strftime('%Y%m%d_%H%M%S')}.png"
        self.mpv.screenshot_to_file(str(out_path))
        self._show_osd(f"Скриншот сохранён: {out_path.name}")

    def _show_media_info(self) -> None:
        vcodec = self.mpv.get_property("video-codec") or "—"
        vw = self.mpv.get_property("width") or 0
        vh = self.mpv.get_property("height") or 0
        fps = self.mpv.get_property("container-fps") or self.mpv.get_property("estimated-vf-fps") or 0
        acodec = self.mpv.get_property("audio-codec-name") or "—"
        hw = self.mpv.hwdec or "software"
        lines = [
            f"Видео: {vcodec} ({vw}×{vh}, {float(fps):.2f} fps)" if vw else f"Видео: {vcodec}",
            f"Аудио: {acodec}   |   Декодер: {hw}",
        ]
        if self._source_kind == "torrent":
            lines.append(f"Торрент: {self._osc_speed_text}   |   {self._osc_peers_text}   |   {self._osc_prog_text}")
        QMessageBox.information(self, "Информация о медиа и потоке", "\n".join(lines))

    def _show_video_context_menu(self) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(MENU_QSS)
        act_play = menu.addAction("Воспроизвести (Пробел)" if self.mpv.paused else "Пауза (Пробел)")
        act_play.triggered.connect(self.mpv.toggle_pause)
        menu.addSeparator()

        m_audio = menu.addMenu("Аудиодорожки")
        if not self._audio_tracks:
            m_audio.addAction("Нет дорожек").setEnabled(False)
        for tr in self._audio_tracks:
            a = m_audio.addAction(tr["label"])
            a.setCheckable(True)
            a.setChecked(bool(tr.get("selected")))
            a.triggered.connect(lambda _c=False, track=tr: self._choose_audio(track))

        m_subs = menu.addMenu("Субтитры")
        any_sub = any(tr.get("selected") for tr in self._sub_tracks)
        a_off = m_subs.addAction("Выключены")
        a_off.setCheckable(True)
        a_off.setChecked(not any_sub)
        a_off.triggered.connect(self._choose_subs_off)
        for tr in self._sub_tracks:
            a = m_subs.addAction(tr["label"])
            a.setCheckable(True)
            a.setChecked(bool(tr.get("selected")))
            a.triggered.connect(lambda _c=False, track=tr: self._choose_sub(track))
        m_subs.addSeparator()
        m_subs.addAction("Загрузить файл субтитров…").triggered.connect(self._pick_external_sub)
        m_subs.addAction("Сдвиг -0.1 с (Z)").triggered.connect(lambda: self._nudge_sub_delay(-0.1))
        m_subs.addAction("Сдвиг +0.1 с (X)").triggered.connect(lambda: self._nudge_sub_delay(0.1))
        m_subs.addAction("Сбросить сдвиг").triggered.connect(lambda: self._nudge_sub_delay(-self._sub_delay_sec))

        m_speed = menu.addMenu("Скорость")
        for spd in SPEED_LADDER:
            a = m_speed.addAction(f"{spd:g}×")
            a.setCheckable(True)
            a.setChecked(abs(self.mpv.speed - spd) < 0.01)
            a.triggered.connect(lambda _c=False, s=spd: (self.mpv.set_speed(s), self._show_osd(f"Скорость {s:g}×")))

        menu.addSeparator()
        a_norm = menu.addAction("Выравнивание громкости (ночной режим)")
        a_norm.setCheckable(True)
        a_norm.setChecked(self.mpv.is_loudnorm_enabled())
        a_norm.triggered.connect(self._toggle_loudnorm)

        a_top = menu.addAction("Поверх всех окон")
        a_top.setCheckable(True)
        a_top.setChecked(self._always_on_top)
        a_top.triggered.connect(self._toggle_always_on_top)

        menu.addSeparator()
        menu.addAction("Сохранить кадр (S)").triggered.connect(self._take_screenshot)
        menu.addAction("Информация о медиа и потоке (I)").triggered.connect(self._show_media_info)
        menu.exec(QCursor.pos())

    def _switch_episode_delta(self, delta: int) -> None:
        if self._active_episode_index is None or not self._episodes:
            return
        target = self._active_episode_index + delta
        if 0 <= target < len(self._episodes):
            self._select_episode(target)

    def _select_episode(self, ep_index: int) -> None:
        self._save_progress()
        self._cancel_next_ep()
        self._pending_resume_sec = None
        self._resume_fallback_tried = False
        self._hide_resume_banner()
        if self._source_kind == "local":
            if 0 <= ep_index < len(self._episodes):
                ep_path = self._episodes[ep_index].get("path")
                if ep_path and Path(ep_path).is_file():
                    self.open_local_video(Path(ep_path), build_playlist=True)
            return
        try:
            self.backend.call_sync(self.backend.torrent.select_episode, ep_index)
            self._set_buffer_text("Переключение серии...")
            self._poll_torrent_status()
        except Exception as exc:
            QMessageBox.warning(self, "Ошибка", str(exc))

    def _start_next_ep_countdown(self) -> None:
        self._next_ep_countdown = 5
        self._osc_next_ep_text = f"Следующая серия через {self._next_ep_countdown} с"
        self._next_ep_timer.start()
        self._push_osc_state()

    def _tick_next_episode(self) -> None:
        self._next_ep_countdown -= 1
        if self._next_ep_countdown <= 0:
            self._play_next_now()
        else:
            self._osc_next_ep_text = f"Следующая серия через {self._next_ep_countdown} с"
            self._push_osc_state()

    def _play_next_now(self) -> None:
        self._cancel_next_ep()
        self._switch_episode_delta(1)

    def _cancel_next_ep(self) -> None:
        self._next_ep_timer.stop()
        if self._osc_next_ep_text:
            self._osc_next_ep_text = ""
            self._push_osc_state()

    # --- Полный экран, настройки, сохранение ---

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def open_settings(self) -> None:
        dlg = SettingsDialog(self.backend, self)
        dlg.exec()
        self._refresh_start_footer()

    def _save_progress(
        self,
        override_position: float | None = None,
        force_completed: bool | None = None,
    ) -> None:
        if self._mode == "start" and override_position is None and force_completed is None:
            return
        if override_position is None and self._pending_resume_sec is not None:
            return
        pos = float(override_position) if override_position is not None else self.mpv.position
        completed = force_completed if force_completed is not None else (True if self._episode_completed else None)
        if override_position is None and force_completed is None and pos < 2.0:
            return

        if self._source_kind == "torrent":
            if not self._info_hash or self._active_file_index is None:
                return
            ep_name = None
            for ep in self._episodes:
                if ep["file_index"] == self._active_file_index:
                    ep_name = ep["name"]
                    break
            self.backend.store.update_progress(
                info_hash=self._info_hash,
                name=self.backend.call_sync(self.backend.torrent.get_torrent_name),
                episode_file_index=self._active_file_index,
                episode_name=ep_name,
                position_sec=pos,
                duration_sec=self.mpv.duration,
                audio_wish=self._audio_wish,
                sub_wish=self._sub_wish,
                completed=completed,
            )
        elif self._source_kind == "local" and self._local_path is not None and self._source_key:
            self.backend.store.update_progress(
                info_hash=self._source_key,
                name=self._local_path.name,
                position_sec=pos,
                duration_sec=self.mpv.duration,
                magnet_or_source=str(self._local_path),
                source_kind="local",
                audio_wish=self._audio_wish,
                sub_wish=self._sub_wish,
                completed=completed,
            )

    # --- Drag & Drop и горячие клавиши ---

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        md = event.mimeData()
        accepted = bool(
            md.hasUrls()
            or (md.hasText() and md.text().strip().lower().startswith(("magnet:", "http://", "https://")))
        )
        if accepted:
            event.acceptProposedAction()
            if hasattr(self, "dnd_overlay"):
                self.dnd_overlay.setGeometry(self.rect().adjusted(8, 8, -8, -8))
                self.dnd_overlay.raise_()
                self.dnd_overlay.show()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        if hasattr(self, "dnd_overlay"):
            self.dnd_overlay.hide()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if hasattr(self, "dnd_overlay"):
            self.dnd_overlay.hide()
        md = event.mimeData()
        if md.hasUrls():
            for url in md.urls():
                if url.scheme().lower() == "magnet":
                    self.open_magnet(url.toString())
                    return
                local = url.toLocalFile()
                if local:
                    self.open_target(local)
                    return
        if md.hasText():
            txt = md.text().strip()
            if txt:
                self.open_target(txt)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        mods = event.modifiers()
        if self._mode != "player":
            if key == Qt.Key.Key_Escape:
                if self.start_magnet_input.text() or self.lbl_input_feedback.isVisible():
                    self.start_magnet_input.clear()
                    self._clear_start_input_feedback()
                    event.accept()
                    return
            if key == Qt.Key.Key_V and (mods & Qt.KeyboardModifier.ControlModifier):
                if not self.start_magnet_input.hasFocus():
                    self._paste_from_clipboard()
                    return
            super().keyPressEvent(event)
            return

        if os.name == "nt" and not (mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            vk = event.nativeVirtualKey()
            if vk in _VK_TO_KEY:
                key = _VK_TO_KEY[vk]

        if key in (Qt.Key.Key_Space, Qt.Key.Key_K):
            was_paused = self.mpv.paused
            self.mpv.toggle_pause()
            self._show_osd("Воспроизведение" if was_paused else "Пауза")
            self.mpv.send_osc_command("show")
        elif key == Qt.Key.Key_Left:
            self.seek_relative(-15 if mods & Qt.KeyboardModifier.ShiftModifier else -5)
            self.mpv.send_osc_command("show")
        elif key == Qt.Key.Key_Right:
            self.seek_relative(15 if mods & Qt.KeyboardModifier.ShiftModifier else 5)
            self.mpv.send_osc_command("show")
        elif key == Qt.Key.Key_J:
            self.seek_relative(-10)
        elif key == Qt.Key.Key_L:
            self.seek_relative(10)
        elif Qt.Key.Key_0 <= key <= Qt.Key.Key_9 and not (mods & Qt.KeyboardModifier.ControlModifier):
            digit = int(key - Qt.Key.Key_0)
            if self.mpv.duration > 0:
                self.seek_absolute(self.mpv.duration * (digit / 10.0), record_undo=True)
                self._show_osd(f"{digit * 10}%")
        elif key == Qt.Key.Key_Up:
            self.nudge_volume(5)
        elif key == Qt.Key.Key_Down:
            self.nudge_volume(-5)
        elif key == Qt.Key.Key_M:
            self.mpv.set_mute(not self.mpv.muted)
        elif key in (Qt.Key.Key_F, Qt.Key.Key_F11) or (
            key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and (mods & Qt.KeyboardModifier.AltModifier)
        ):
            self.toggle_fullscreen()
        elif key == Qt.Key.Key_Escape:
            self.mpv.send_osc_command("close-drawer")
        elif key == Qt.Key.Key_E:
            self.mpv.send_osc_command("toggle-drawer")
        elif key in (Qt.Key.Key_F1, Qt.Key.Key_Question):
            self.mpv.send_osc_command("toggle-help")
        elif key == Qt.Key.Key_H:
            self.go_home()
        elif key == Qt.Key.Key_N:
            self._switch_episode_delta(1)
        elif key == Qt.Key.Key_P:
            self._switch_episode_delta(-1)
        elif key == Qt.Key.Key_BracketLeft:
            self.jump_chapter(-1)
        elif key == Qt.Key.Key_BracketRight:
            self.jump_chapter(1)
        elif key == Qt.Key.Key_Comma:
            self.mpv.frame_step(-1)
        elif key == Qt.Key.Key_Period:
            self.mpv.frame_step(1)
        elif key == Qt.Key.Key_C:
            self._toggle_subtitles_smart()
        elif key == Qt.Key.Key_Z and not (mods & Qt.KeyboardModifier.ControlModifier):
            self._nudge_sub_delay(-0.1)
        elif key == Qt.Key.Key_X:
            self._nudge_sub_delay(0.1)
        elif key == Qt.Key.Key_S:
            self._take_screenshot()
        elif key == Qt.Key.Key_I:
            self._show_media_info()
        elif key == Qt.Key.Key_Backspace or (key == Qt.Key.Key_Z and mods & Qt.KeyboardModifier.ControlModifier):
            self.undo_seek()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event) -> None:
        self._save_progress()
        _set_prevent_sleep(False)
        self._vol_save_timer.stop()
        try:
            is_max = bool(self.isMaximized())
            geo = self.normalGeometry() if (is_max or self.isFullScreen()) else self.geometry()
            self.backend.store.update_settings(
                volume=self._saved_volume,
                muted=self._saved_muted,
                window_width=max(780, geo.width()),
                window_height=max(480, geo.height()),
                window_maximized=is_max,
                window_x=geo.x(),
                window_y=geo.y(),
            )
        except Exception:
            pass
        self._poll_timer.stop()
        self._save_timer.stop()
        self.mpv.stop()
        self.backend.shutdown()
        super().closeEvent(event)
