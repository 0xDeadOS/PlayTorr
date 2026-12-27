"""Миксин открытия источников (magnet, .torrent, URL, локальные видеофайлы и папки)."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox

from backend.state_store import compute_resume_position, local_history_key
from backend.torrent_manager import (
    extract_info_hash_from_magnet,
    extract_info_hash_from_torrent_bytes,
    inspect_torrent_files,
)
from desktop.dialogs import EpisodePickerDialog
from desktop.start_view import (
    AUDIO_EXTS,
    SUB_EXTS,
    VIDEO_EXTS,
    _natural_sort_key,
    _reveal_in_explorer,
    find_local_external_audio,
    format_bytes,
)

logger = logging.getLogger("playtorr.ui")


class SourceOpenerMixin:
    """Открытие magnet-ссылок, .torrent-файлов/URL, локальных видео и папок."""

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
            if ext in AUDIO_EXTS and self._mode == "player":
                self.ensure_mpv_started()
                self.mpv.add_audio(str(p.resolve()), title=p.stem, select=True)
                self._show_osd(f"Аудиодорожка подключена: {p.name}")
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
                req = urllib.request.Request(url, headers={"User-Agent": "PlayTorr/1.0"})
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
        full_dl_indices: list[int] = []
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
            full_dl_indices = dlg.selected_full_download_file_indices()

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
        if full_dl_indices:
            self.backend.call_sync(self.backend.torrent.set_full_download_files, full_dl_indices)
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
            wait_msg = f"Получение метаданных magnet…  Пиры: {st.get('num_peers', 0)} / Сиды: {st.get('num_seeds', 0)}"
            if self._mode == "player":
                self._set_buffer_text(wait_msg)
            else:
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

            full_dl_indices: list[int] = []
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
                full_dl_indices = dlg.selected_full_download_file_indices()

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
            if full_dl_indices:
                self.backend.call_sync(self.backend.torrent.set_full_download_files, full_dl_indices)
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
        self._pending_local_external_audio = find_local_external_audio(resolved)
        self.mpv.load_url(str(resolved), start_sec=resume_sec)
        if resume_sec > 0:
            self._show_resume_banner(resume_sec)
        else:
            self._hide_resume_banner()
        self._push_osc_state(force=True)

