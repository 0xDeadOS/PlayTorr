"""Миксин управления воспроизведением: опрос торрента, сигналы mpv, субтитры, главы и серии."""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QFileDialog, QMenu, QMessageBox

from backend.smart_features import (
    SPEED_LADDER,
    describe_track,
    lookup_external_skip_segments,
    match_track,
)
from backend.state_store import (
    compute_resume_position,
    is_position_completed,
)
from desktop.start_view import (
    SUB_EXTS,
    _set_prevent_sleep,
    format_bytes,
    format_time,
    poster_path_for_key,
)
from desktop.styles import MENU_QSS

logger = logging.getLogger("playtorr.ui")

POSTER_MIN_POSITION_SEC = 5.0
POSTER_CAPTURE_INTERVAL_SEC = 60.0


class PlaybackControllerMixin:
    """Обработка сигналов mpv, опроса торрента, дорожек, глав/AniSkip и автопереключения серий."""

    # --- Опрос торрента ---

    def _poll_torrent_status(self) -> None:
        if self._pending_magnet_pick is not None:
            st = self.backend.call_sync(self.backend.torrent.get_status)
            if st.get("state") == "error" or st.get("error"):
                err_msg = st.get("error") or "Не удалось получить метаданные"
                self._cancel_pending_magnet_pick(stop_torrent=True)
                self._show_open_error(str(err_msg), inline=(self._mode == "start"))
            elif st.get("has_metadata"):
                self._finish_pending_magnet_pick(st)
            else:
                self._update_magnet_wait_card(st)
            return
        if self._mode == "start":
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
        if st.get("active_file_index") == self._active_file_index and st.get("file_progress") is not None:
            self._active_file_progress = max(0.0, min(1.0, float(st["file_progress"])))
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
            self._active_file_progress = (
                max(0.0, min(1.0, float(st["file_progress"])))
                if st.get("file_progress") is not None
                else None
            )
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
            self._schedule_torrent_external_audio(ih, int(f_idx))
        else:
            self._push_osc_state()

    def _schedule_torrent_external_audio(self, info_hash: str, file_index: int) -> None:
        ep = self.backend.call_sync(self.backend.torrent.get_active_episode)
        if not ep or int(ep["file_index"]) != file_index:
            return
        audio_files = list(ep.get("audio_files") or [])
        for af in audio_files:
            af_fi = int(af["file_index"])
            self.backend.call_sync(self.backend.torrent.pin_audio_file, af_fi)
            stream_url = self.backend.raw_stream_url(info_hash, af_fi, str(af.get("name") or f"audio_{af_fi}.mka"))
            label = str(af.get("label") or af.get("name") or f"Audio {af_fi}")
            self.mpv.add_audio(stream_url, title=label, select=False)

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
        if self._source_kind == "local":
            pending_ext_audio = getattr(self, "_pending_local_external_audio", None) or []
            self._pending_local_external_audio = []
            for audio_path, label in pending_ext_audio:
                self.mpv.add_audio(str(audio_path), title=label, select=False)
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

    def _current_history_key(self) -> str:
        if self._source_kind == "torrent" and self._info_hash:
            return str(self._info_hash)
        if self._source_kind == "local" and self._source_key:
            return str(self._source_key)
        return ""

    def _prepare_poster_capture_path(self, force: bool = False) -> Path | None:
        if not self._mpv_started or self._mode != "player":
            return None
        if not self._source_key or self._file_loaded_for_key != self._source_key:
            return None
        if self._pending_resume_sec is not None:
            return None
        if float(self.mpv.position or 0.0) < POSTER_MIN_POSITION_SEC:
            return None
        history_key = self._current_history_key()
        if not history_key:
            return None
        if (
            not force
            and self._last_poster_capture_key == self._source_key
            and (time.monotonic() - self._last_poster_capture_at) < POSTER_CAPTURE_INTERVAL_SEC
        ):
            return None
        out_path = poster_path_for_key(self.backend.store.data_dir, history_key)
        if out_path is None:
            return None
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.debug("Не удалось создать папку постеров %s: %s", out_path.parent, exc)
            return None
        return out_path

    def _capture_poster_frame(
        self,
        force: bool = False,
        wait: bool = False,
        timeout: float = 0.8,
    ) -> bool:
        out_path = self._prepare_poster_capture_path(force=force)
        if out_path is None:
            return False
        try:
            self.mpv.screenshot_to_file(str(out_path), wait=wait, timeout=timeout)
            self._last_poster_capture_at = time.monotonic()
            self._last_poster_capture_key = self._source_key
            return True
        except Exception as exc:
            logger.debug("Не удалось сохранить кадр постера: %s", exc)
            return False

    def _on_pause_changed(self, paused: bool) -> None:
        _set_prevent_sleep(self._mode == "player" and not paused)
        if paused:
            self._capture_poster_frame(force=True, wait=False)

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
        if not is_position_completed(self.mpv.position, self.mpv.duration):
            # Защита от ложного «досмотрено» при обрыве потока / таймауте куска
            self._episode_completed = False
            self._save_progress(force_completed=False)
            msg = "Поток прерван до конца серии. Позиция сохранена."
            self._set_buffer_text(msg)
            self._show_osd(msg, duration_ms=3000)
            return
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

