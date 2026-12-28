"""Диалоговые окна PlayTorr: настройки/кэш и выбор файла/серии."""

from __future__ import annotations

import threading
from typing import Any

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from app import EmbeddedBackendServer, get_managed_cache_size
from backend.state_store import is_position_completed
from desktop.icons import svg_icon, svg_pixmap
from desktop.start_view import (
    ElidedLabel,
    _enable_windows_dark_titlebar,
    _make_mouse_transparent,
    format_bytes,
    format_time,
)
from desktop.styles import APP_QSS
from desktop.win_associations import (
    are_associations_registered,
    register_file_associations,
    unregister_file_associations,
)


def _plural_video_files(count: int) -> str:
    """Корректное русское склонение для количества видеофайлов."""
    n = abs(int(count))
    mod100 = n % 100
    mod10 = n % 10
    if 11 <= mod100 <= 14:
        word = "видеофайлов"
    elif mod10 == 1:
        word = "видеофайл"
    elif 2 <= mod10 <= 4:
        word = "видеофайла"
    else:
        word = "видеофайлов"
    return f"{count} {word}"


class _EpisodePickerItemWidget(QWidget):
    """Карточка строки выбора файла/серии в EpisodePickerDialog."""

    def __init__(
        self,
        number: int,
        title: str,
        meta_text: str,
        is_completed: bool = False,
        resume_text: str = "",
        tooltip_text: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setStyleSheet("background: transparent;")

        row = QHBoxLayout(self)
        row.setContentsMargins(12, 8, 12, 8)
        row.setSpacing(12)

        num_box = QLabel(str(number))
        num_box.setMinimumWidth(28)
        num_box.setFixedHeight(28)
        num_box.setAlignment(Qt.AlignmentFlag.AlignCenter)
        num_box.setStyleSheet(
            "background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.10);"
            " border-radius: 6px; padding: 0 6px; font-size: 12px; font-weight: 700; color: #d4d8e0;"
        )
        _make_mouse_transparent(num_box)
        row.addWidget(num_box)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(3)

        lbl_title = ElidedLabel(title, elide_mode=Qt.TextElideMode.ElideMiddle)
        lbl_title.setStyleSheet("font-size: 13px; font-weight: 600; color: #f2f4f8;")
        if tooltip_text:
            lbl_title.setToolTip(tooltip_text)
        _make_mouse_transparent(lbl_title)
        col.addWidget(lbl_title)

        sub_row = QHBoxLayout()
        sub_row.setContentsMargins(0, 0, 0, 0)
        sub_row.setSpacing(8)

        lbl_meta = ElidedLabel(meta_text, elide_mode=Qt.TextElideMode.ElideRight)
        lbl_meta.setStyleSheet("font-size: 11px; color: #8f96a3;")
        _make_mouse_transparent(lbl_meta)
        sub_row.addWidget(lbl_meta, 1)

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
            db_txt.setStyleSheet(
                "font-size: 10px; font-weight: 600; color: #6ee7b7; border: none; background: transparent;"
            )
            db_l.addWidget(db_ico)
            db_l.addWidget(db_txt)
            _make_mouse_transparent(done_badge)
            _make_mouse_transparent(db_ico)
            _make_mouse_transparent(db_txt)
            sub_row.addWidget(done_badge, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        elif resume_text:
            lbl_resume = QLabel(resume_text)
            lbl_resume.setStyleSheet("font-size: 11px; font-weight: 600; color: #38bdf8; background: transparent;")
            _make_mouse_transparent(lbl_resume)
            sub_row.addWidget(lbl_resume, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        col.addLayout(sub_row)
        row.addLayout(col, 1)


class EpisodePickerDialog(QDialog):
    """Диалог выбора файла/серии перед входом в плеер для многотомных раздач."""

    def __init__(
        self,
        title: str,
        episodes: list[dict[str, Any]],
        store,
        info_hash: str | None = None,
        default_file_index: int | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._episodes = list(episodes)
        self._selected_ep: dict[str, Any] | None = None
        self._allow_full_download = bool(info_hash)
        self._full_download_checks: dict[int, QCheckBox] = {}
        self.setWindowTitle("Выбор файла для просмотра")
        self.setMinimumSize(560, 440)
        self.resize(620, 500)
        self.setStyleSheet(APP_QSS)
        _enable_windows_dark_titlebar(self)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 16)
        layout.setSpacing(12)

        total_size = sum(int(ep.get("size") or 0) for ep in self._episodes)
        hdr = ElidedLabel(title or "Раздача", elide_mode=Qt.TextElideMode.ElideMiddle)
        hdr.setStyleSheet("font-size: 16px; font-weight: 700; color: #f2f4f8;")
        sub = QLabel(f"{_plural_video_files(len(self._episodes))}  •  {format_bytes(total_size)}")
        sub.setStyleSheet("font-size: 12px; color: #8f96a3;")
        layout.addWidget(hdr)
        layout.addWidget(sub)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Поиск по названию файла…")
        self.search_input.textChanged.connect(self._apply_filter)
        self.search_input.setVisible(len(self._episodes) >= 6)
        layout.addWidget(self.search_input)

        self.list_widget = QListWidget()
        self.list_widget.setObjectName("episodePickerList")
        self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_widget.setCursor(Qt.CursorShape.PointingHandCursor)
        self.list_widget.itemDoubleClicked.connect(self._accept_selected)
        layout.addWidget(self.list_widget, 1)

        default_row = 0
        for idx, ep in enumerate(self._episodes):
            f_idx = int(ep["file_index"])
            rel = str(ep.get("rel_path") or ep.get("name") or f"file_{f_idx}").replace("\\", "/")
            if "/" in rel:
                subfolder, file_name = rel.rsplit("/", 1)
                display_title = file_name or str(ep.get("name") or rel)
            else:
                subfolder = ""
                display_title = str(ep.get("name") or rel)
            tooltip_name = rel if subfolder else display_title
            size_txt = format_bytes(int(ep.get("size") or 0))
            is_completed = False
            resume_txt = ""
            if info_hash and store is not None:
                ep_prog = store.get_episode_progress(info_hash, f_idx)
                if ep_prog:
                    pos_v = ep_prog.get("position_sec")
                    dur_v = ep_prog.get("duration_sec")
                    if ep_prog.get("completed") or is_position_completed(pos_v, dur_v):
                        is_completed = True
                    elif pos_v and float(pos_v) >= 5.0:
                        resume_txt = f"Продолжить с {format_time(float(pos_v))}"

            meta_parts = [p for p in (size_txt, subfolder) if p]
            meta_txt = "  •  ".join(meta_parts)

            li = QListWidgetItem("")
            li.setSizeHint(QSize(0, 56))
            li.setToolTip(tooltip_name)
            li.setData(Qt.ItemDataRole.UserRole, ep)
            self.list_widget.addItem(li)
            row_widget = _EpisodePickerItemWidget(
                number=idx + 1,
                title=display_title,
                meta_text=meta_txt,
                is_completed=is_completed,
                resume_text=resume_txt,
                tooltip_text=tooltip_name,
            )
            if self._allow_full_download:
                cb = QCheckBox()
                cb.setToolTip("Скачать этот файл полностью в фоне")
                cb.setChecked(bool(ep.get("is_full_download", False)))
                cb.setStyleSheet("QCheckBox { background: transparent; margin-right: 4px; }")
                row_layout = row_widget.layout()
                if row_layout is not None:
                    row_layout.addWidget(cb, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self._full_download_checks[f_idx] = cb
            self.list_widget.setItemWidget(li, row_widget)
            if default_file_index is not None and f_idx == int(default_file_index):
                default_row = idx

        if self.list_widget.count() > 0:
            self.list_widget.setCurrentRow(default_row)

        footer = QHBoxLayout()
        if self._allow_full_download and len(self._episodes) > 0:
            self.btn_select_all_dl = QPushButton("Скачать весь сезон")
            self.btn_select_all_dl.setMinimumHeight(36)
            self.btn_select_all_dl.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_select_all_dl.clicked.connect(self._toggle_all_full_download)
            footer.addWidget(self.btn_select_all_dl)
        footer.addStretch()
        btn_cancel = QPushButton("Отмена")
        btn_cancel.setMinimumHeight(36)
        btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_cancel.clicked.connect(self.reject)
        btn_play = QPushButton("Смотреть")
        btn_play.setObjectName("primaryBtn")
        btn_play.setIcon(svg_icon("play", size=14, color="#0d0e11", active_color="#000000"))
        btn_play.setIconSize(QSize(14, 14))
        btn_play.setMinimumHeight(36)
        btn_play.setDefault(True)
        btn_play.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_play.clicked.connect(self._accept_selected)
        footer.addWidget(btn_cancel)
        footer.addWidget(btn_play)
        layout.addLayout(footer)

    def _apply_filter(self, query: str) -> None:
        q = (query or "").strip().lower()
        first_visible = -1
        for i in range(self.list_widget.count()):
            item = self.list_widget.item(i)
            ep = item.data(Qt.ItemDataRole.UserRole) or {}
            hay = f"{ep.get('rel_path', '')} {ep.get('name', '')}".lower()
            visible = (not q) or (q in hay)
            item.setHidden(not visible)
            if visible and first_visible < 0:
                first_visible = i
        cur = self.list_widget.currentItem()
        if (cur is None or cur.isHidden()) and first_visible >= 0:
            self.list_widget.setCurrentRow(first_visible)

    def _accept_selected(self) -> None:
        cur = self.list_widget.currentItem()
        if cur is not None and not cur.isHidden():
            self._selected_ep = cur.data(Qt.ItemDataRole.UserRole)
            self.accept()

    def _toggle_all_full_download(self) -> None:
        if not self._full_download_checks:
            return
        all_checked = all(cb.isChecked() for cb in self._full_download_checks.values())
        target = not all_checked
        for cb in self._full_download_checks.values():
            cb.setChecked(target)
        if hasattr(self, "btn_select_all_dl"):
            self.btn_select_all_dl.setText("Снять выделение" if target else "Скачать весь сезон")

    def selected_full_download_file_indices(self) -> list[int]:
        """Возвращает индексы файлов, отмеченных для полного фонового скачивания."""
        return sorted(fi for fi, cb in self._full_download_checks.items() if cb.isChecked())

    def selected_file_index(self) -> int | None:
        if not self._selected_ep:
            return None
        return int(self._selected_ep["file_index"])

    def selected_episode_index(self) -> int | None:
        if not self._selected_ep:
            return None
        return int(self._selected_ep["index"])


class SettingsDialog(QDialog):
    """Окно настроек папки загрузок, раздачи (seeding) и очистки кэша."""

    cacheSizeReady = Signal(object)
    cacheCleared = Signal(object, str)

    def __init__(self, backend: EmbeddedBackendServer, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.backend = backend
        self.setWindowTitle("Настройки и кэш")
        self.setMinimumWidth(520)
        self.setStyleSheet(APP_QSS)
        _enable_windows_dark_titlebar(self)
        self.cacheSizeReady.connect(self._on_cache_size_ready)
        self.cacheCleared.connect(self._on_cache_cleared)
        self._last_cache_size_bytes = 0

        settings = backend.store.get_settings()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)

        hdr = QLabel("Настройки и кэш")
        hdr.setStyleSheet("font-size: 17px; font-weight: 700; color: #f2f4f8;")
        layout.addWidget(hdr)

        dl_card = QFrame()
        dl_card.setObjectName("sectionCard")
        dl_l = QVBoxLayout(dl_card)
        dl_l.setContentsMargins(16, 14, 16, 14)
        dl_l.setSpacing(10)

        sec1 = QLabel("Загрузки и поведение")
        sec1.setStyleSheet("font-size: 12px; font-weight: 700; color: #b8bfc9; border: none; background: transparent;")
        dl_l.addWidget(sec1)

        lbl_dir = QLabel("Папка для загрузок:")
        lbl_dir.setStyleSheet("color: #8f96a3; font-size: 12px; border: none; background: transparent;")
        dl_l.addWidget(lbl_dir)

        dir_row = QHBoxLayout()
        dir_row.setSpacing(8)
        self.dir_input = QLineEdit(str(settings.get("download_dir", "")))
        btn_browse = QPushButton("Обзор…")
        btn_browse.setIcon(svg_icon("folder_open", size=15, color="#d4d8e0", active_color="#ffffff"))
        btn_browse.setIconSize(QSize(15, 15))
        btn_browse.setMinimumHeight(38)
        btn_browse.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_browse.clicked.connect(self._browse_dir)
        dir_row.addWidget(self.dir_input, 1)
        dir_row.addWidget(btn_browse)
        dl_l.addLayout(dir_row)

        self.seeding_cb = QCheckBox("Раздавать (seeding) после завершения загрузки")
        self.seeding_cb.setChecked(bool(settings.get("seeding_enabled", False)))
        dl_l.addWidget(self.seeding_cb)

        self.cleanup_cb = QCheckBox("Автоматически очищать кэш загрузок при выходе")
        self.cleanup_cb.setChecked(bool(settings.get("cleanup_on_exit", False)))
        dl_l.addWidget(self.cleanup_cb)

        self.aniskip_cb = QCheckBox("Искать таймкоды заставок аниме через AniSkip (если нет глав)")
        self.aniskip_cb.setChecked(bool(settings.get("aniskip_enabled", False)))
        dl_l.addWidget(self.aniskip_cb)

        self.hdr_cb = QCheckBox("Настоящий HDR-вывод (mpv gpu-next, применится после перезапуска)")
        self.hdr_cb.setChecked(bool(settings.get("hdr_enabled", False)))
        dl_l.addWidget(self.hdr_cb)

        assoc_row = QHBoxLayout()
        assoc_row.setSpacing(8)
        self.btn_assoc_register = QPushButton("Ассоциировать .torrent и magnet:")
        self.btn_assoc_register.setMinimumHeight(32)
        self.btn_assoc_register.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_assoc_register.clicked.connect(self._register_associations)
        self.btn_assoc_remove = QPushButton("Удалить ассоциации")
        self.btn_assoc_remove.setMinimumHeight(32)
        self.btn_assoc_remove.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_assoc_remove.clicked.connect(self._unregister_associations)
        assoc_row.addWidget(self.btn_assoc_register, 1)
        assoc_row.addWidget(self.btn_assoc_remove)
        dl_l.addLayout(assoc_row)
        self._sync_assoc_buttons()

        layout.addWidget(dl_card)

        net_card = QFrame()
        net_card.setObjectName("sectionCard")
        nc_l = QVBoxLayout(net_card)
        nc_l.setContentsMargins(16, 12, 16, 12)
        nc_l.setSpacing(8)

        sec_net = QLabel("Сеть и дорожки по умолчанию")
        sec_net.setStyleSheet("font-size: 12px; font-weight: 700; color: #b8bfc9; border: none; background: transparent;")
        nc_l.addWidget(sec_net)

        spd_row = QHBoxLayout()
        spd_row.setSpacing(10)
        lbl_dl_lim = QLabel("Скачивание:")
        lbl_dl_lim.setStyleSheet("color: #8f96a3; font-size: 12px; border: none; background: transparent;")
        self.dl_limit_spin = QSpinBox()
        self.dl_limit_spin.setRange(0, 500000)
        self.dl_limit_spin.setSingleStep(512)
        self.dl_limit_spin.setSpecialValueText("Без лимита")
        self.dl_limit_spin.setSuffix(" КБ/с")
        self.dl_limit_spin.setValue(max(0, int(settings.get("download_limit_kbps", 0) or 0)))

        lbl_ul_lim = QLabel("Отдача:")
        lbl_ul_lim.setStyleSheet("color: #8f96a3; font-size: 12px; border: none; background: transparent;")
        self.ul_limit_spin = QSpinBox()
        self.ul_limit_spin.setRange(0, 500000)
        self.ul_limit_spin.setSingleStep(256)
        self.ul_limit_spin.setSpecialValueText("Без лимита")
        self.ul_limit_spin.setSuffix(" КБ/с")
        self.ul_limit_spin.setValue(max(0, int(settings.get("upload_limit_kbps", 0) or 0)))

        spd_row.addWidget(lbl_dl_lim)
        spd_row.addWidget(self.dl_limit_spin, 1)
        spd_row.addWidget(lbl_ul_lim)
        spd_row.addWidget(self.ul_limit_spin, 1)
        nc_l.addLayout(spd_row)

        langs_row = QHBoxLayout()
        langs_row.setSpacing(10)
        a_col = QVBoxLayout()
        a_col.setSpacing(3)
        lbl_pa = QLabel("Языки аудио (приоритет):")
        lbl_pa.setStyleSheet("color: #8f96a3; font-size: 11px; border: none; background: transparent;")
        self.pref_audio_input = QLineEdit(str(settings.get("preferred_audio_langs", "")))
        self.pref_audio_input.setPlaceholderText("rus, ukr, jpn, eng")
        self.pref_audio_input.setFixedHeight(32)
        a_col.addWidget(lbl_pa)
        a_col.addWidget(self.pref_audio_input)

        s_col = QVBoxLayout()
        s_col.setSpacing(3)
        lbl_ps = QLabel("Языки субтитров (приоритет):")
        lbl_ps.setStyleSheet("color: #8f96a3; font-size: 11px; border: none; background: transparent;")
        self.pref_sub_input = QLineEdit(str(settings.get("preferred_sub_langs", "")))
        self.pref_sub_input.setPlaceholderText("rus, ukr, eng")
        self.pref_sub_input.setFixedHeight(32)
        s_col.addWidget(lbl_ps)
        s_col.addWidget(self.pref_sub_input)

        langs_row.addLayout(a_col, 1)
        langs_row.addLayout(s_col, 1)
        nc_l.addLayout(langs_row)

        vpn_row = QHBoxLayout()
        vpn_row.setSpacing(8)
        lbl_iface = QLabel("Интерфейс (VPN):")
        lbl_iface.setStyleSheet("color: #8f96a3; font-size: 11px; border: none; background: transparent;")
        self.net_iface_input = QLineEdit(str(settings.get("network_interface", "")))
        self.net_iface_input.setPlaceholderText("Все интерфейсы")
        self.net_iface_input.setFixedHeight(32)

        lbl_port = QLabel("Порт:")
        lbl_port.setStyleSheet("color: #8f96a3; font-size: 11px; border: none; background: transparent;")
        self.listen_port_spin = QSpinBox()
        self.listen_port_spin.setRange(1024, 65535)
        self.listen_port_spin.setValue(max(1024, min(65535, int(settings.get("listen_port", 6881) or 6881))))

        lbl_enc = QLabel("Шифрование:")
        lbl_enc.setStyleSheet("color: #8f96a3; font-size: 11px; border: none; background: transparent;")
        self.enc_combo = QComboBox()
        for e_label, e_val in (("Включено", "enabled"), ("Принудительно", "forced"), ("Выключено", "disabled")):
            self.enc_combo.addItem(e_label, e_val)
        saved_enc = str(settings.get("encryption_mode", "enabled") or "enabled").lower()
        enc_idx = self.enc_combo.findData(saved_enc)
        self.enc_combo.setCurrentIndex(enc_idx if enc_idx >= 0 else 0)

        vpn_row.addWidget(lbl_iface)
        vpn_row.addWidget(self.net_iface_input, 1)
        vpn_row.addWidget(lbl_port)
        vpn_row.addWidget(self.listen_port_spin)
        vpn_row.addWidget(lbl_enc)
        vpn_row.addWidget(self.enc_combo)
        nc_l.addLayout(vpn_row)
        layout.addWidget(net_card)

        cache_card = QFrame()
        cache_card.setObjectName("sectionCard")
        cc_outer = QVBoxLayout(cache_card)
        cc_outer.setContentsMargins(16, 12, 16, 12)
        cc_outer.setSpacing(10)

        cc_l = QHBoxLayout()
        cc_l.setSpacing(12)

        cc_txt = QVBoxLayout()
        cc_txt.setSpacing(2)
        sec2 = QLabel("Кэш на диске")
        sec2.setStyleSheet("font-size: 12px; font-weight: 700; color: #b8bfc9; border: none; background: transparent;")
        self.cache_lbl = QLabel()
        self.cache_lbl.setStyleSheet("font-size: 15px; font-weight: 700; color: #f2f4f8; border: none; background: transparent;")
        cc_txt.addWidget(sec2)
        cc_txt.addWidget(self.cache_lbl)

        btn_clear = QPushButton("Очистить кэш")
        btn_clear.setObjectName("dangerBtn")
        btn_clear.setIcon(svg_icon("trash", size=15, color="#fda4af", active_color="#ffe4e6"))
        btn_clear.setIconSize(QSize(15, 15))
        btn_clear.setMinimumHeight(36)
        btn_clear.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_clear.clicked.connect(self._clear_cache)
        self.btn_clear = btn_clear

        cc_l.addLayout(cc_txt, 1)
        cc_l.addWidget(btn_clear)
        cc_outer.addLayout(cc_l)

        quota_row = QHBoxLayout()
        quota_row.setSpacing(10)
        lbl_q = QLabel("Лимит кэша (LRU-очистка):")
        lbl_q.setStyleSheet("color: #8f96a3; font-size: 12px; border: none; background: transparent;")
        self.quota_combo = QComboBox()
        for q_label, q_gb in (("Без лимита", 0), ("20 ГБ", 20), ("50 ГБ", 50), ("100 ГБ", 100)):
            self.quota_combo.addItem(q_label, q_gb)
        saved_q = int(settings.get("cache_quota_gb", 0) or 0)
        q_idx = self.quota_combo.findData(saved_q)
        self.quota_combo.setCurrentIndex(q_idx if q_idx >= 0 else 0)
        self.quota_combo.currentIndexChanged.connect(self._update_quota_bar)
        self.cache_quota_info = QLabel("")
        self.cache_quota_info.setStyleSheet("color: #94a3b8; font-size: 11px; border: none; background: transparent;")
        quota_row.addWidget(lbl_q)
        quota_row.addWidget(self.quota_combo)
        quota_row.addStretch()
        quota_row.addWidget(self.cache_quota_info)
        cc_outer.addLayout(quota_row)

        self.cache_quota_bar = QProgressBar()
        self.cache_quota_bar.setObjectName("quotaBar")
        self.cache_quota_bar.setRange(0, 100)
        self.cache_quota_bar.setTextVisible(False)
        self.cache_quota_bar.hide()
        cc_outer.addWidget(self.cache_quota_bar)

        self._refresh_cache_size()
        layout.addWidget(cache_card)

        footer = QHBoxLayout()
        footer.addStretch()
        btn_cancel = QPushButton("Отмена")
        btn_cancel.setMinimumHeight(36)
        btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_cancel.clicked.connect(self.reject)
        self.btn_cancel = btn_cancel
        btn_save = QPushButton("Сохранить")
        btn_save.setObjectName("primaryBtn")
        btn_save.setMinimumHeight(36)
        btn_save.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_save.clicked.connect(self._save)
        self.btn_save = btn_save
        footer.addWidget(btn_cancel)
        footer.addWidget(btn_save)
        layout.addLayout(footer)

    def _refresh_cache_size(self) -> None:
        self.cache_lbl.setText("Подсчёт…")

        def _calc() -> None:
            try:
                size = get_managed_cache_size(self.backend.store, resume_dir=self.backend.torrent.resume_dir)
            except Exception:
                size = 0
            self.cacheSizeReady.emit(int(size))

        threading.Thread(target=_calc, name="cache_size_calc", daemon=True).start()

    def _on_cache_size_ready(self, size: object) -> None:
        self._last_cache_size_bytes = max(0, int(size or 0))
        self.cache_lbl.setText(format_bytes(self._last_cache_size_bytes))
        self._update_quota_bar()

    def _update_quota_bar(self) -> None:
        quota_gb = int(self.quota_combo.currentData() or 0)
        if quota_gb <= 0:
            self.cache_quota_bar.hide()
            self.cache_quota_info.setText("")
            return
        quota_bytes = quota_gb * (1024 ** 3)
        pct = int(round(max(0.0, min(1.0, self._last_cache_size_bytes / quota_bytes)) * 100))
        self.cache_quota_bar.setValue(pct)
        self.cache_quota_bar.show()
        self.cache_quota_info.setText(f"{format_bytes(self._last_cache_size_bytes)} / {quota_gb} ГБ")

    def _browse_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Выберите папку для загрузок", self.dir_input.text())
        if chosen:
            self.dir_input.setText(chosen)

    def _clear_cache(self) -> None:
        ans = QMessageBox.question(
            self,
            "Очистка кэша",
            "Удалить загруженные файлы раздач PlayTorr? Посторонние файлы в папке не затрагиваются.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self.btn_clear.setEnabled(False)
            self.btn_save.setEnabled(False)
            self.btn_cancel.setEnabled(False)
            self.cache_lbl.setText("Очистка кэша…")

            def _do_clear() -> None:
                try:
                    freed = int(self.backend.clear_cache_sync())
                    self.cacheCleared.emit(freed, "")
                except Exception as exc:
                    self.cacheCleared.emit(0, str(exc))

            threading.Thread(target=_do_clear, name="cache_clear_worker", daemon=True).start()

    def _on_cache_cleared(self, freed: object, err: str) -> None:
        self.btn_clear.setEnabled(True)
        self.btn_save.setEnabled(True)
        self.btn_cancel.setEnabled(True)
        self._refresh_cache_size()
        if err:
            QMessageBox.warning(self, "Ошибка очистки", err)
        else:
            QMessageBox.information(self, "Готово", f"Кэш очищен. Освобождено: {format_bytes(int(freed or 0))}")

    def _sync_assoc_buttons(self) -> None:
        if not hasattr(self, "btn_assoc_register") or not hasattr(self, "btn_assoc_remove"):
            return
        reg = are_associations_registered()
        self.btn_assoc_remove.setEnabled(reg)

    def _register_associations(self) -> None:
        try:
            register_file_associations()
            self._sync_assoc_buttons()
            QMessageBox.information(
                self,
                "Готово",
                "PlayTorr зарегистрирован для файлов .torrent и ссылок magnet: (в HKCU).",
            )
        except Exception as exc:
            QMessageBox.warning(self, "Ошибка", f"Не удалось зарегистрировать ассоциации: {exc}")

    def _unregister_associations(self) -> None:
        try:
            unregister_file_associations()
            self._sync_assoc_buttons()
            QMessageBox.information(self, "Готово", "Ассоциации .torrent и magnet: удалены.")
        except Exception as exc:
            QMessageBox.warning(self, "Ошибка", f"Не удалось удалить ассоциации: {exc}")

    def _save(self) -> None:
        quota_gb = int(self.quota_combo.currentData() or 0)
        dl_kbps = int(self.dl_limit_spin.value())
        ul_kbps = int(self.ul_limit_spin.value())
        net_iface = self.net_iface_input.text().strip()
        listen_port = int(self.listen_port_spin.value())
        enc_mode = str(self.enc_combo.currentData() or "enabled")
        updated = self.backend.store.update_settings(
            download_dir=self.dir_input.text().strip() or None,
            cleanup_on_exit=self.cleanup_cb.isChecked(),
            seeding_enabled=self.seeding_cb.isChecked(),
            aniskip_enabled=self.aniskip_cb.isChecked(),
            hdr_enabled=self.hdr_cb.isChecked(),
            cache_quota_gb=quota_gb,
            download_limit_kbps=dl_kbps,
            upload_limit_kbps=ul_kbps,
            preferred_audio_langs=self.pref_audio_input.text().strip(),
            preferred_sub_langs=self.pref_sub_input.text().strip(),
            network_interface=net_iface,
            listen_port=listen_port,
            encryption_mode=enc_mode,
        )
        self.backend.call_sync(self.backend.torrent.set_download_dir, self.backend.store.get_download_dir())
        self.backend.call_sync(self.backend.torrent.set_seeding_enabled, bool(updated.get("seeding_enabled", False)))
        self.backend.call_sync(self.backend.torrent.set_speed_limits, dl_kbps, ul_kbps)
        self.backend.call_sync(self.backend.torrent.set_network_settings, net_iface, listen_port, enc_mode)
        if quota_gb > 0:
            threading.Thread(
                target=self.backend.enforce_cache_quota_sync,
                name="tvp_quota_apply",
                daemon=True,
            ).start()
        self.accept()
