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

from PySide6.QtCore import QEvent, QEventLoop, QPoint, QRect, QSize, Qt, QTimer, Signal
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
    QAbstractButton,
    QAbstractItemView,
    QApplication,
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
    delete_managed_torrent,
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
from backend.titles import format_episode_label, pretty_title
from backend.torrent_manager import (
    extract_info_hash_from_magnet,
    extract_info_hash_from_torrent_bytes,
    inspect_torrent_files,
)
from desktop.dialogs import EpisodePickerDialog, SettingsDialog
from desktop.icons import svg_icon, svg_pixmap
from desktop.mpv_controller import MpvController
from desktop.thumbnail_service import ThumbnailService
from desktop.start_view import (
    SUB_EXTS,
    VIDEO_EXTS,
    ActiveSessionCard,
    ContinueCard,
    ElidedLabel,
    HistoryItemWidget,
    ShutdownDialog,
    _enable_windows_dark_titlebar,
    _natural_sort_key,
    _path_size_bytes,
    _reveal_in_explorer,
    _set_prevent_sleep,
    format_bytes,
    format_magnet_wait_state,
    format_time,
    poster_path_for_key,
)
from desktop.styles import APP_QSS, MENU_QSS

logger = logging.getLogger("playtorr.ui")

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


from desktop.history_panel import HistoryPanelMixin
from desktop.playback_controller import PlaybackControllerMixin
from desktop.source_opener import SourceOpenerMixin
from desktop.video_surface import VideoSurface


class MainWindow(SourceOpenerMixin, HistoryPanelMixin, PlaybackControllerMixin, QMainWindow):
    """Главное нативное окно PlayTorr."""

    externalSkipReady = Signal(str, list)  # source_key, chapters
    subtitleDownloaded = Signal(str, str, str)  # expected_source_key, file_path, title
    torrentUrlFetched = Signal(int, object, str)  # req_id, tmp_path | None, error
    footerCacheSizeReady = Signal(int, object)  # req_id, size_bytes (object для > 2 ГБ)
    _shutdownFinished = Signal()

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
        self._continue_entry_data: dict[str, Any] | None = None
        self._continue_episodes_folder = ""
        self._last_poster_capture_at: float = 0.0
        self._last_poster_capture_key: str = ""
        self._footer_cache_req_id = 0
        self._footer_cache_bytes: int | None = None
        self._shutting_down = False
        self._shutdown_dialog: ShutdownDialog | None = None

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
        self._active_file_progress: float | None = None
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
        self._temp_subs_dir = Path(tempfile.gettempdir()) / "playtorr_subs"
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
        self._refresh_start_footer()

    def _build_start_view(self) -> None:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(28, 26, 28, 24)
        outer.setSpacing(0)

        content_wrap = QWidget()
        content_wrap.setMaximumWidth(820)
        content_wrap.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(content_wrap)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(20)

        # Верхняя строка: логотип + название + настройки
        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(12)
        hdr_icon = QLabel()
        hdr_icon.setPixmap(svg_pixmap("brand_play", size=34, color="#f2f4f8"))
        hdr_text = QLabel("PlayTorr")
        hdr_text.setStyleSheet("font-size: 22px; font-weight: 700; color: #f2f4f8; letter-spacing: -0.3px;")

        btn_settings = QPushButton("Настройки")
        btn_settings.setIcon(svg_icon("settings", size=15, color="#d4d8e0", active_color="#ffffff"))
        btn_settings.setIconSize(QSize(15, 15))
        btn_settings.setMinimumHeight(34)
        btn_settings.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_settings.clicked.connect(self.open_settings)

        hdr_row.addWidget(hdr_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        hdr_row.addWidget(hdr_text, 0, Qt.AlignmentFlag.AlignVCenter)
        hdr_row.addStretch(1)
        hdr_row.addWidget(btn_settings, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(hdr_row)

        # Карточка открытия источника
        card = QFrame()
        card.setObjectName("sectionCard")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(16, 16, 16, 16)
        cl.setSpacing(8)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.start_magnet_input = QLineEdit()
        self.start_magnet_input.setObjectName("startInput")
        self.start_magnet_input.setMinimumHeight(44)
        self.start_magnet_input.setPlaceholderText("Вставьте magnet или ссылку — или перетащите файл в окно")
        self.start_magnet_input.returnPressed.connect(self._on_start_magnet)
        self.start_magnet_input.textChanged.connect(self._on_start_input_text_changed)

        btn_go = QPushButton("Смотреть")
        btn_go.setObjectName("primaryBtn")
        btn_go.setIcon(svg_icon("play", size=14, color="#0d0e11", active_color="#000000"))
        btn_go.setIconSize(QSize(14, 14))
        btn_go.setMinimumHeight(44)
        btn_go.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_go.clicked.connect(self._on_start_magnet)
        self.btn_start_go = btn_go

        btn_pick_file = QPushButton("Выбрать файл…")
        btn_pick_file.setObjectName("actionTileBtn")
        btn_pick_file.setIcon(svg_icon("folder_open", size=15, color="#f2f4f8", active_color="#ffffff"))
        btn_pick_file.setIconSize(QSize(15, 15))
        btn_pick_file.setMinimumHeight(44)
        btn_pick_file.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_pick_file.clicked.connect(self._pick_source_file)
        self.btn_start_pick_file = btn_pick_file

        row.addWidget(self.start_magnet_input, 1)
        row.addWidget(btn_go)
        row.addWidget(btn_pick_file)
        cl.addLayout(row)

        self.lbl_input_feedback = QLabel("")
        self.lbl_input_feedback.setWordWrap(True)
        self.lbl_input_feedback.setStyleSheet("color: #fb7185; font-size: 11px; border: none; background: transparent;")
        self.lbl_input_feedback.hide()
        cl.addWidget(self.lbl_input_feedback)

        layout.addWidget(card)

        # Баннер активной сессии при возврате на Главную (в едином стиле с ContinueCard)
        self.active_session_card = ActiveSessionCard(
            on_resume=self._return_to_active_session,
            on_stop=self._stop_active_session,
        )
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
        self.lbl_magnet_wait_meta = QLabel("Ищем пиров")
        self.lbl_magnet_wait_meta.setStyleSheet(
            "font-size: 11px; color: #5ab0ff; border: none; background: transparent;"
        )
        self.lbl_magnet_wait_hint = QLabel("")
        self.lbl_magnet_wait_hint.setWordWrap(True)
        self.lbl_magnet_wait_hint.setStyleSheet(
            "font-size: 11px; color: #fbbf24; border: none; background: transparent;"
        )
        self.lbl_magnet_wait_hint.hide()
        mw_txt.addWidget(self.lbl_magnet_wait_title)
        mw_txt.addWidget(self.lbl_magnet_wait_meta)
        mw_txt.addWidget(self.lbl_magnet_wait_hint)
        btn_cancel_mw = QPushButton("Отмена")
        btn_cancel_mw.setObjectName("dangerBtn")
        btn_cancel_mw.setMinimumHeight(32)
        btn_cancel_mw.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_cancel_mw.clicked.connect(lambda: self._cancel_pending_magnet_pick(stop_torrent=True))
        self.btn_cancel_magnet_wait = btn_cancel_mw
        mw_l.addLayout(mw_txt, 1)
        mw_l.addWidget(btn_cancel_mw, 0, Qt.AlignmentFlag.AlignVCenter)
        self.magnet_wait_card.hide()
        layout.addWidget(self.magnet_wait_card)

        # Карточка быстрого продолжения самого свежего незавершённого просмотра
        self.continue_card = ContinueCard(
            on_continue=self._on_continue_card_play,
            on_episodes=self._on_continue_card_episodes,
            on_menu=self._on_continue_card_menu,
        )
        self.continue_card.hide()
        layout.addWidget(self.continue_card)

        # Секция «Недавнее»
        self.history_section = QWidget()
        hs_l = QVBoxLayout(self.history_section)
        hs_l.setContentsMargins(0, 4, 0, 0)
        hs_l.setSpacing(8)

        hist_hdr = QHBoxLayout()
        lbl_hist = QLabel("Недавнее")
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

        # Поиск и фильтры истории (показываются при >= 10 записях или активном фильтре)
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

        # Крупная зона перетаскивания при пустой истории
        self.history_empty_card = QFrame()
        self.history_empty_card.setObjectName("emptyDropZone")
        self.history_empty_card.setMinimumHeight(160)
        self.history_empty_card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        he_l = QVBoxLayout(self.history_empty_card)
        he_l.setAlignment(Qt.AlignmentFlag.AlignCenter)
        he_l.setContentsMargins(28, 32, 28, 32)
        he_l.setSpacing(10)
        he_ico = QLabel()
        he_ico.setAlignment(Qt.AlignmentFlag.AlignCenter)
        he_ico.setPixmap(svg_pixmap("folder_video", size=44, color="#5ab0ff"))
        he_ico.setStyleSheet("border: none; background: transparent;")
        self.lbl_empty_title = QLabel("Перетащите сюда magnet, .torrent или видео")
        self.lbl_empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_empty_title.setWordWrap(True)
        self.lbl_empty_title.setStyleSheet(
            "font-size: 16px; font-weight: 600; color: #f2f4f8; border: none; background: transparent;"
        )
        self.lbl_empty_sub = QLabel(
            "Или вставьте ссылку в поле выше — недавние просмотры появятся здесь"
        )
        self.lbl_empty_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_empty_sub.setWordWrap(True)
        self.lbl_empty_sub.setStyleSheet(
            "font-size: 12px; color: #a4abb8; border: none; background: transparent;"
        )
        he_l.addWidget(he_ico)
        he_l.addWidget(self.lbl_empty_title)
        he_l.addWidget(self.lbl_empty_sub)
        self.history_empty_card.hide()
        layout.addWidget(self.history_empty_card, 1)

        layout.addStretch(0)

        # Футер стартового экрана: кэш + свободное место + раздача/интерфейс
        self.start_footer = QFrame()
        self.start_footer.setStyleSheet(
            "QFrame { background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.08);"
            " border-radius: 8px; }"
        )
        sf_l = QHBoxLayout(self.start_footer)
        sf_l.setContentsMargins(12, 8, 10, 8)
        sf_l.setSpacing(10)
        self.lbl_footer_cache = ElidedLabel("Кэш: …", elide_mode=Qt.TextElideMode.ElideRight)
        self.lbl_footer_cache.setStyleSheet("font-size: 11px; color: #a4abb8; border: none; background: transparent;")
        self.lbl_footer_net = ElidedLabel("", elide_mode=Qt.TextElideMode.ElideRight)
        self.lbl_footer_net.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.lbl_footer_net.setStyleSheet("font-size: 11px; color: #a4abb8; border: none; background: transparent;")
        self.btn_open_dl = QPushButton("Открыть папку")
        self.btn_open_dl.setMinimumHeight(28)
        self.btn_open_dl.setIcon(svg_icon("folder_open", size=13, color="#cbd5e1", active_color="#ffffff"))
        self.btn_open_dl.setIconSize(QSize(13, 13))
        self.btn_open_dl.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_open_dl.clicked.connect(self._open_download_dir)
        sf_l.addWidget(self.lbl_footer_cache, 1)
        sf_l.addWidget(self.lbl_footer_net, 1)
        sf_l.addWidget(self.btn_open_dl)
        layout.addWidget(self.start_footer)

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

        # Всплывающая миниатюра над seekbar для уже скачанных участков
        self._thumb_service = ThumbnailService(self)
        self._thumb_service.thumbnailReady.connect(self._on_thumbnail_ready)
        self._thumb_hover_ratio = 0.0
        self._thumb_hover_bucket = -1
        self._thumb_popup = QFrame(self)
        self._thumb_popup.setWindowFlags(
            Qt.WindowType.ToolTip
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self._thumb_popup.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._thumb_popup.setStyleSheet(
            "QFrame { background: rgba(12, 15, 22, 238); border: 1px solid rgba(255,255,255,0.18); border-radius: 6px; }"
        )
        tp_l = QVBoxLayout(self._thumb_popup)
        tp_l.setContentsMargins(4, 4, 4, 4)
        tp_l.setSpacing(2)
        self._thumb_img_lbl = QLabel()
        self._thumb_img_lbl.setFixedSize(208, 117)
        self._thumb_img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._thumb_img_lbl.setStyleSheet("border: none; background: #000000; border-radius: 4px;")
        self._thumb_time_lbl = QLabel("")
        self._thumb_time_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._thumb_time_lbl.setStyleSheet("font-size: 11px; font-weight: 600; color: #e2e8f0; border: none; background: transparent;")
        tp_l.addWidget(self._thumb_img_lbl)
        tp_l.addWidget(self._thumb_time_lbl)
        self._thumb_popup.hide()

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
        self.footerCacheSizeReady.connect(self._on_footer_cache_size_ready)

    def _on_thumbnail_ready(self, source_key: str, bucket_sec: int, image_path: str) -> None:
        if source_key != self._source_key or bucket_sec != self._thumb_hover_bucket:
            return
        if self._mode != "player" or not Path(image_path).is_file():
            return
        self._show_thumb_popup(image_path, float(bucket_sec), self._thumb_hover_ratio)

    def _show_thumb_popup(self, image_path: str, target_sec: float, ratio: float) -> None:
        from PySide6.QtGui import QPixmap

        pix = QPixmap(image_path)
        if pix.isNull():
            return
        self._thumb_img_lbl.setPixmap(
            pix.scaled(
                self._thumb_img_lbl.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
        self._thumb_time_lbl.setText(format_time(target_sec))
        self._thumb_popup.adjustSize()
        surf_pos = self.video_surface.mapToGlobal(QPoint(0, 0))
        surf_w = max(1, self.video_surface.width())
        surf_h = max(1, self.video_surface.height())
        px = int(surf_pos.x() + ratio * surf_w - self._thumb_popup.width() / 2)
        px = max(surf_pos.x() + 8, min(surf_pos.x() + surf_w - self._thumb_popup.width() - 8, px))
        py = int(surf_pos.y() + surf_h - 108 - self._thumb_popup.height())
        self._thumb_popup.move(px, max(surf_pos.y() + 8, py))
        self._thumb_popup.show()

    def _hide_thumb_popup(self) -> None:
        self._thumb_hover_bucket = -1
        if hasattr(self, "_thumb_popup"):
            self._thumb_popup.hide()

    def ensure_mpv_started(self) -> None:
        if self._mpv_started:
            return
        hwnd = int(self.video_surface.winId())
        hdr_enabled = bool(self.backend.store.get_settings().get("hdr_enabled", False))
        self.mpv.start(hwnd, native_osc=True, hdr_enabled=hdr_enabled)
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

    def _reset_playback_state(self) -> None:
        self._info_hash = None
        self._local_path = None
        self._active_episode_index = None
        self._active_file_index = None
        self._active_file_progress = None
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
        self._last_poster_capture_at = 0.0
        self._last_poster_capture_key = ""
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
        self._capture_poster_frame(force=True, wait=True, timeout=0.8)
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
        self._refresh_active_session_banner()
        self._refresh_history()
        self._refresh_start_footer()
        self.start_magnet_input.setFocus()

    def _has_active_session(self) -> bool:
        if self._source_kind == "local" and self._local_path is not None:
            return True
        if self._source_kind == "torrent":
            st = self.backend.call_sync(self.backend.torrent.get_status)
            return st.get("state") not in ("idle", None)
        return False

    def _refresh_active_session_banner(self) -> None:
        if self._mode != "start":
            return
        was_visible = not self.active_session_card.isHidden()
        if self._source_kind == "torrent":
            st = self.backend.call_sync(self.backend.torrent.get_status)
            state = st.get("state")
            err = st.get("error")
            if state not in ("idle", None):
                raw_name = str(st.get("name") or "Magnet-раздача")
                display_title, season, episode = pretty_title(raw_name)
                ep_name = ""
                active_fi = self._active_file_index if self._active_file_index is not None else st.get("active_file_index")
                episodes_src = self._episodes or st.get("episodes") or []
                if active_fi is not None:
                    for ep in episodes_src:
                        if ep.get("file_index") == active_fi:
                            ep_name = str(ep.get("name") or "")
                            break
                if ep_name:
                    ep_clean, ep_season, ep_episode = pretty_title(ep_name)
                    if ep_season is not None or ep_episode is not None:
                        ep_label = format_episode_label(ep_season, ep_episode)
                    else:
                        ep_label = ep_clean
                else:
                    ep_label = format_episode_label(season, episode)
                tooltip_title = f"{raw_name}\n{ep_name}" if (ep_name and ep_name != raw_name) else raw_name

                pct = int(round((st.get("file_progress") or 0) * 100))
                peers = st.get("num_peers", 0)
                seeds = st.get("num_seeds", 0)
                pos_v = float(self.mpv.position or 0.0)
                dur_v = float(self.mpv.duration or 0.0)
                if dur_v > 0:
                    progress_pct = int(round(max(0.0, min(1.0, pos_v / dur_v)) * 100))
                    time_text = f"{format_time(pos_v)} из {format_time(dur_v)}"
                    show_progress = True
                else:
                    progress_pct = pct
                    time_text = format_time(pos_v) if pos_v >= 5.0 else ""
                    show_progress = pct > 0
                resume_btn_text = f"Вернуться к {format_time(pos_v)}" if pos_v >= 5.0 else "Вернуться"

                if state == "error" or err:
                    meta_color = "#fb7185"
                    meta_text = f"Ошибка раздачи: {err or 'неизвестная ошибка'}"
                elif state == "metadata":
                    meta_color = "#5ab0ff"
                    meta_text = f"Получение метаданных… · Пиры: {peers} / Сиды: {seeds}"
                elif state == "seeding":
                    meta_color = "#7ee2b0"
                    up_spd = format_bytes(st.get("upload_rate", 0))
                    seeding_on = bool(self.backend.store.get_settings().get("seeding_enabled", False))
                    meta_text = (
                        f"Загружено 100% · Раздача ↑ {up_spd}/с · Пиры: {peers}"
                        if seeding_on
                        else "Загружено 100% · Готово к просмотру"
                    )
                else:
                    meta_color = "#5ab0ff"
                    spd = format_bytes(st.get("download_rate", 0))
                    meta_text = f"Загружено {pct}% · ↓ {spd}/с · Пиры: {peers}"

                poster_key = str(st.get("info_hash") or self._info_hash or "")
                self.active_session_card.set_session(
                    title=display_title,
                    tooltip_title=tooltip_title,
                    ep_label=ep_label,
                    meta_text=meta_text,
                    meta_color=meta_color,
                    time_text=time_text,
                    progress_pct=progress_pct,
                    show_progress=show_progress,
                    resume_btn_text=resume_btn_text,
                    poster_path=poster_path_for_key(self.backend.store.data_dir, poster_key),
                )
                self.active_session_card.show()
                if not was_visible:
                    self._refresh_history()
                return
        elif self._source_kind == "local" and self._local_path is not None:
            raw_name = self._local_path.name
            display_title, season, episode = pretty_title(raw_name)
            ep_label = format_episode_label(season, episode)
            pos_v = float(self.mpv.position or 0.0)
            dur_v = float(self.mpv.duration or 0.0)
            if dur_v > 0:
                progress_pct = int(round(max(0.0, min(1.0, pos_v / dur_v)) * 100))
                time_text = f"{format_time(pos_v)} из {format_time(dur_v)}"
                show_progress = True
            else:
                progress_pct = 0
                time_text = format_time(pos_v) if pos_v >= 5.0 else ""
                show_progress = False
            resume_btn_text = f"Вернуться к {format_time(pos_v)}" if pos_v >= 5.0 else "Вернуться"
            self.active_session_card.set_session(
                title=display_title,
                tooltip_title=str(self._local_path),
                ep_label=ep_label,
                meta_text="Локальное видео",
                meta_color="#a4abb8",
                time_text=time_text,
                progress_pct=progress_pct,
                show_progress=show_progress,
                resume_btn_text=resume_btn_text,
                poster_path=poster_path_for_key(self.backend.store.data_dir, self._source_key),
            )
            self.active_session_card.show()
            if not was_visible:
                self._refresh_history()
            return
        self.active_session_card.hide()
        if was_visible:
            self._refresh_history()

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
        elif action == "seek-hover" and len(args) >= 4:
            if self._mode == "player" and self._current_media_url and self.mpv.duration > 0:
                try:
                    hover_t = float(args[2])
                    ratio = float(args[3])
                except ValueError:
                    return
                self._thumb_hover_ratio = ratio
                self._thumb_hover_bucket = self._thumb_service.bucket_for(hover_t, self.mpv.duration)
                is_local = self._source_kind == "local"
                img_path = self._thumb_service.request_thumbnail(
                    source_key=self._source_key,
                    media_source=self._current_media_url,
                    target_sec=hover_t,
                    duration=self.mpv.duration,
                    ranges=self._osc_ranges,
                    is_local=is_local,
                )
                if img_path:
                    self._show_thumb_popup(img_path, hover_t, ratio)
                else:
                    self._thumb_popup.hide()
        elif action == "seek-hover-end":
            self._hide_thumb_popup()
        elif action == "start-window-drag":
            if self._mode == "player" and not self.isFullScreen() and not self.isMaximized():
                self.video_surface._left_down = False
                wh = self.windowHandle()
                if wh is not None:
                    wh.startSystemMove()
        elif action == "osc-visible" and len(args) >= 3:
            if str(args[2]) == "0" and self._mode == "player":
                self._hide_thumb_popup()
                self.video_surface.setCursor(Qt.CursorShape.BlankCursor)
            else:
                self.video_surface.unsetCursor()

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
            try:
                st = self.backend.call_sync(self.backend.torrent.get_status) or {}
            except Exception:
                st = {}
            ep_progress: float | None = None
            if (
                st.get("info_hash") == self._info_hash
                and st.get("active_file_index") == self._active_file_index
                and st.get("file_progress") is not None
            ):
                ep_progress = float(st["file_progress"])
            elif self._active_file_progress is not None:
                ep_progress = float(self._active_file_progress)
            else:
                for ep in self._episodes:
                    if ep.get("file_index") == self._active_file_index and ep.get("progress") is not None:
                        ep_progress = float(ep["progress"])
                        break
            episodes_list = st.get("episodes") or self._episodes
            episodes_count = len(episodes_list) if episodes_list else None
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
                episode_progress=ep_progress,
                episodes_count=episodes_count,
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
        if override_position is None and force_completed is None:
            self._capture_poster_frame(force=False, wait=False)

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

        # Всплывающая миниатюра над seekbar для уже скачанных участков
        self._thumb_service = ThumbnailService(self)
        self._thumb_service.thumbnailReady.connect(self._on_thumbnail_ready)
        self._thumb_hover_ratio = 0.0
        self._thumb_hover_bucket = -1
        self._thumb_popup = QFrame(self)
        self._thumb_popup.setWindowFlags(
            Qt.WindowType.ToolTip
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self._thumb_popup.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._thumb_popup.setStyleSheet(
            "QFrame { background: rgba(12, 15, 22, 238); border: 1px solid rgba(255,255,255,0.18); border-radius: 6px; }"
        )
        tp_l = QVBoxLayout(self._thumb_popup)
        tp_l.setContentsMargins(4, 4, 4, 4)
        tp_l.setSpacing(2)
        self._thumb_img_lbl = QLabel()
        self._thumb_img_lbl.setFixedSize(208, 117)
        self._thumb_img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._thumb_img_lbl.setStyleSheet("border: none; background: #000000; border-radius: 4px;")
        self._thumb_time_lbl = QLabel("")
        self._thumb_time_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._thumb_time_lbl.setStyleSheet("font-size: 11px; font-weight: 600; color: #e2e8f0; border: none; background: transparent;")
        tp_l.addWidget(self._thumb_img_lbl)
        tp_l.addWidget(self._thumb_time_lbl)
        self._thumb_popup.hide()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if hasattr(self, "dnd_overlay"):
            self.dnd_overlay.hide()

        # Всплывающая миниатюра над seekbar для уже скачанных участков
        self._thumb_service = ThumbnailService(self)
        self._thumb_service.thumbnailReady.connect(self._on_thumbnail_ready)
        self._thumb_hover_ratio = 0.0
        self._thumb_hover_bucket = -1
        self._thumb_popup = QFrame(self)
        self._thumb_popup.setWindowFlags(
            Qt.WindowType.ToolTip
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self._thumb_popup.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._thumb_popup.setStyleSheet(
            "QFrame { background: rgba(12, 15, 22, 238); border: 1px solid rgba(255,255,255,0.18); border-radius: 6px; }"
        )
        tp_l = QVBoxLayout(self._thumb_popup)
        tp_l.setContentsMargins(4, 4, 4, 4)
        tp_l.setSpacing(2)
        self._thumb_img_lbl = QLabel()
        self._thumb_img_lbl.setFixedSize(208, 117)
        self._thumb_img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._thumb_img_lbl.setStyleSheet("border: none; background: #000000; border-radius: 4px;")
        self._thumb_time_lbl = QLabel("")
        self._thumb_time_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._thumb_time_lbl.setStyleSheet("font-size: 11px; font-weight: 600; color: #e2e8f0; border: none; background: transparent;")
        tp_l.addWidget(self._thumb_img_lbl)
        tp_l.addWidget(self._thumb_time_lbl)
        self._thumb_popup.hide()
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

    def _can_start_enter_continue(self) -> bool:
        if self._mode != "start" or self._pending_magnet_pick is not None:
            return False
        if self.start_magnet_input.text().strip():
            return False
        fw = self.focusWidget() or QApplication.focusWidget()
        w = fw
        while w is not None and w is not self:
            if isinstance(w, (QLineEdit, QAbstractButton, QAbstractItemView)):
                return False
            w = w.parentWidget()
        if not self.active_session_card.isHidden() and self._has_active_session():
            return True
        if self._continue_entry_data is not None and not self.continue_card.isHidden():
            return True
        return False

    def _trigger_start_enter_continue(self) -> bool:
        if not self._can_start_enter_continue():
            return False
        if not self.active_session_card.isHidden() and self._has_active_session():
            self._return_to_active_session()
            return True
        if self._continue_entry_data is not None and not self.continue_card.isHidden():
            self._on_continue_card_play()
            return True
        return False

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
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
                mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier)
            ):
                if self._trigger_start_enter_continue():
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

    def _shutdown_status_text(self) -> str:
        try:
            if self.backend.store.get_settings().get("cleanup_on_exit"):
                return "Сохранение и очистка кэша…"
        except Exception:
            pass
        if self._source_kind == "torrent":
            return "Сохранение прогресса и данных раздачи…"
        return "Завершение работы…"

    def closeEvent(self, event) -> None:
        if self._shutting_down:
            event.ignore()
            return
        self._shutting_down = True

        self._save_progress()
        _set_prevent_sleep(False)
        self._vol_save_timer.stop()
        self._poll_timer.stop()
        self._save_timer.stop()
        self._resume_timer.stop()
        self._next_ep_timer.stop()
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

        poster_target = self._prepare_poster_capture_path(force=True)
        was_visible = self.isVisible()
        center_pt = self.frameGeometry().center()
        status_text = self._shutdown_status_text()
        self.hide()

        done_ev = threading.Event()
        loop = QEventLoop(self)
        self._shutdownFinished.connect(loop.quit, Qt.ConnectionType.QueuedConnection)

        def _do_shutdown() -> None:
            if poster_target is not None:
                try:
                    self.mpv.screenshot_to_file(str(poster_target), wait=True, timeout=0.8)
                except Exception:
                    pass
            try:
                self.mpv.stop()
            except Exception:
                pass
            try:
                self.backend.shutdown()
            except Exception:
                pass
            finally:
                done_ev.set()
                self._shutdownFinished.emit()

        threading.Thread(target=_do_shutdown, name="tvp_shutdown", daemon=True).start()

        show_timer: QTimer | None = None
        if was_visible:
            show_timer = QTimer(self)
            show_timer.setSingleShot(True)
            show_timer.setInterval(150)

            def _show_dialog() -> None:
                if done_ev.is_set() or self._shutdown_dialog is not None:
                    return
                dlg = ShutdownDialog(status_text)
                dlg.center_on(center_pt)
                self._shutdown_dialog = dlg
                dlg.show()

            show_timer.timeout.connect(_show_dialog)
            show_timer.start()

        guard_timer = QTimer(self)
        guard_timer.setSingleShot(True)
        guard_timer.setInterval(12000)
        guard_timer.timeout.connect(loop.quit)
        guard_timer.start()

        try:
            if not done_ev.is_set():
                loop.exec()
        finally:
            if show_timer is not None:
                show_timer.stop()
                show_timer.deleteLater()
            guard_timer.stop()
            guard_timer.deleteLater()
            try:
                self._shutdownFinished.disconnect(loop.quit)
            except (TypeError, RuntimeError):
                pass
            if self._shutdown_dialog is not None:
                self._shutdown_dialog.force_close()
                self._shutdown_dialog.deleteLater()
                self._shutdown_dialog = None

        super().closeEvent(event)
