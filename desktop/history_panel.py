"""Миксин панели истории просмотров (фильтрация, поиск, группировка, удаление файлов)."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QPoint, QSize, Qt
from PySide6.QtWidgets import QDialog, QListWidgetItem, QMenu, QMessageBox

from app import delete_managed_path, delete_managed_torrent
from backend.state_store import is_position_completed
from backend.titles import format_episode_label, pretty_title
from desktop.dialogs import EpisodePickerDialog
from desktop.icons import svg_icon
from desktop.start_view import (
    HistoryItemWidget,
    _path_size_bytes,
    _reveal_in_explorer,
    delete_poster_for_key,
    format_bytes,
    format_relative_time,
    format_remaining_time,
    format_time,
    poster_path_for_key,
)
from desktop.styles import MENU_QSS


def _extract_item_episode_progress(item: dict[str, Any]) -> float | None:
    """Извлекает долю скачанного для текущей серии из записи истории."""
    raw = item.get("episode_progress")
    if raw is None:
        ep_fi = item.get("episode_file_index")
        episodes = item.get("episodes")
        if ep_fi is not None and isinstance(episodes, dict):
            ep_rec = episodes.get(str(int(ep_fi)))
            if isinstance(ep_rec, dict):
                raw = ep_rec.get("episode_progress")
    if raw is None:
        return None
    try:
        return max(0.0, min(1.0, float(raw)))
    except (TypeError, ValueError):
        return None


def build_history_status(
    kind: str,
    item: dict[str, Any],
    has_managed_on_disk: bool,
    disk_size_bytes: int,
) -> tuple[str, str]:
    """Возвращает (status_text, status_kind) для правой колонки карточки истории."""
    if kind == "local":
        return ("Ваш файл", "local")
    if kind in ("magnet", "torrent_file"):
        ep_progress = _extract_item_episode_progress(item)
        if has_managed_on_disk:
            # Размер папки раздачи не означает, что текущая серия скачана целиком
            if ep_progress is None:
                return ("", "")
            pct = int(round(ep_progress * 100))
            if ep_progress >= 0.995 or pct >= 100:
                if disk_size_bytes > 0:
                    return (f"✓ На диске · {format_bytes(disk_size_bytes)}", "on_disk")
                return ("✓ На диске", "on_disk")
            if pct > 0:
                return (f"Скачано {pct}%", "partial")
            return ("", "")
        if (
            bool(item.get("managed_path"))
            or ("managed_path" in item and item.get("managed_path") is None)
            or (ep_progress is not None)
        ):
            return ("Нет на диске", "missing")
        return ("", "")
    return ("", "")


def build_history_entries(
    history_items: Iterable[dict[str, Any]],
    resolve_torrent_copy: Callable[[dict[str, Any]], Path | None],
    get_disk_size: Callable[[Path], int] | None = None,
) -> list[dict[str, Any]]:
    """Собирает и сортирует записи истории без создания Qt-виджетов."""
    raw_entries: list[dict[str, Any]] = []
    local_groups: dict[str, list[dict[str, Any]]] = {}

    for item in history_items:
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
            resolved_torrent = resolve_torrent_copy(item)
            if resolved_torrent is None:
                continue
        elif kind == "local":
            if not src or not Path(src).is_file():
                continue
        else:
            continue

        raw_title = str(item.get("name") or ih)
        display_title, season, episode = pretty_title(raw_title)

        raw_ep = str(item["episode_name"]) if item.get("episode_name") and kind != "local" else ""
        ep_label = ""
        if raw_ep:
            ep_clean, ep_season, ep_episode = pretty_title(raw_ep)
            if ep_season is not None or ep_episode is not None:
                season = ep_season
                episode = ep_episode
                ep_label = format_episode_label(ep_season, ep_episode)
            else:
                ep_label = ep_clean
        else:
            ep_label = format_episode_label(season, episode)

        episodes_count: int | None = None
        raw_ec = item.get("episodes_count")
        if raw_ec is not None:
            try:
                ec_int = int(raw_ec)
                if ec_int > 1:
                    episodes_count = ec_int
            except (TypeError, ValueError):
                episodes_count = None
        if ep_label and episode is not None and episodes_count is not None:
            ep_label = f"{ep_label} из {episodes_count}"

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
                pos_txt = format_remaining_time(p_f, d_f)
                progress_pct = int(round(max(0.0, min(1.0, p_f / d_f)) * 100))
            else:
                pos_txt = format_time(p_f)
        else:
            pos_txt = "Начало"

        disk_size_bytes = 0
        managed_p_str = item.get("managed_path")
        has_managed_on_disk = bool(
            kind in ("magnet", "torrent_file") and managed_p_str and Path(str(managed_p_str)).exists()
        )
        if has_managed_on_disk and get_disk_size is not None:
            disk_size_bytes = get_disk_size(Path(str(managed_p_str)))

        status_text, status_kind = build_history_status(
            kind=kind,
            item=item,
            has_managed_on_disk=has_managed_on_disk,
            disk_size_bytes=disk_size_bytes,
        )

        tooltip_title = f"{raw_title}\n{raw_ep}" if (raw_ep and raw_ep != raw_title) else raw_title

        sub_parts = [p for p in (ep_label, pos_txt) if p]
        subtitle = " · ".join(sub_parts)
        ent: dict[str, Any] = {
            "item": item,
            "kind": kind,
            "raw_title": raw_title,
            "tooltip_title": tooltip_title,
            "display_title": display_title,
            "season": season,
            "episode": episode,
            "ep_label": ep_label,
            "pos_txt": pos_txt,
            "subtitle": subtitle,
            "status_text": status_text,
            "status_kind": status_kind,
            "episodes_count": episodes_count,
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
        folder_clean, _, _ = pretty_title(folder_path.name)
        ep_part = latest["ep_label"] or latest["display_title"]
        latest["display_title"] = folder_clean or latest["display_title"]
        latest["raw_title"] = str(folder_path)
        latest["tooltip_title"] = str(folder_path)
        sub_parts = [ep_part]
        if latest["pos_txt"]:
            sub_parts.append(latest["pos_txt"])
        sub_parts.append(f"{len(group_items)} сер.")
        latest["subtitle"] = " · ".join(sub_parts)
        latest["grouped_local_keys"] = [
            str(e["item"].get("info_hash") or "") for e in group_items if e["item"].get("info_hash")
        ]
        latest["grouped_local_folder"] = str(folder_path)
        entries.append(latest)

    # Незавершённые записи показываем выше просмотренных
    entries.sort(key=lambda e: (1 if e["is_done"] else 0, -float(e["item"].get("updated_at") or 0)))
    return entries


def select_continue_entry(entries: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    """Возвращает самую свежую по updated_at незавершённую запись или None."""
    best: dict[str, Any] | None = None
    best_ts = float("-inf")
    for ent in entries:
        if ent.get("is_done"):
            continue
        ts = float(ent["item"].get("updated_at") or 0.0)
        if best is None or ts > best_ts:
            best = ent
            best_ts = ts
    return best


def build_history_payload(ent: dict[str, Any]) -> dict[str, Any]:
    """Формирует словарь данных записи для открытия и контекстного меню."""
    payload = dict(ent["item"])
    payload["_resolved_kind"] = ent["kind"]
    payload["_is_done"] = ent["is_done"]
    payload["_has_resume"] = ent["has_resume"]
    payload["_disk_size_bytes"] = ent["disk_size_bytes"]
    if ent.get("grouped_local_keys"):
        payload["_grouped_local_keys"] = ent["grouped_local_keys"]
        payload["_grouped_local_folder"] = ent["grouped_local_folder"]
    if ent.get("resolved_torrent") is not None:
        payload["_resolved_torrent_path"] = str(ent["resolved_torrent"])
    return payload


def is_series_entry(ent: dict[str, Any], local_folder_has_multiple: bool = False) -> bool:
    """Определяет, нужно ли показывать кнопку «Все серии» для записи."""
    kind = ent.get("kind")
    if kind == "local":
        return bool(ent.get("grouped_local_folder")) or bool(local_folder_has_multiple)
    if kind in ("magnet", "torrent_file"):
        item = ent.get("item") or {}
        if item.get("episodes_count") is not None:
            try:
                return int(item["episodes_count"]) > 1
            except (TypeError, ValueError):
                pass
        if ent.get("season") is not None or ent.get("episode") is not None:
            return True
        if isinstance(item.get("episodes"), dict) and len(item["episodes"]) > 1:
            return True
        return False
    return False


class HistoryPanelMixin:
    """Отображение, фильтрация, контекстное меню и безопасное удаление записей истории."""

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
        entries = build_history_entries(
            self.backend.store.get_history(),
            self.backend.store.resolve_torrent_copy,
            get_disk_size=self._cached_path_size_bytes,
        )

        has_active_session = self._has_active_session() if hasattr(self, "_has_active_session") else False
        continue_ent = None if has_active_session else select_continue_entry(entries)

        if continue_ent is not None and hasattr(self, "continue_card"):
            c_item = continue_ent["item"]
            c_kind = continue_ent["kind"]
            c_payload = build_history_payload(continue_ent)
            local_folder_str = ""
            local_has_multiple = False
            if c_kind == "local":
                if continue_ent.get("grouped_local_folder"):
                    local_folder_str = str(continue_ent["grouped_local_folder"])
                    local_has_multiple = True
                else:
                    src = str(c_item.get("magnet_or_source") or "")
                    if src:
                        parent = Path(src).parent
                        if len(self._scan_folder_videos(parent)) >= 2:
                            local_folder_str = str(parent.resolve())
                            local_has_multiple = True
            show_episodes = is_series_entry(continue_ent, local_folder_has_multiple=local_has_multiple)

            pos_val = c_item.get("position_sec")
            dur_val = c_item.get("duration_sec")
            dur_f = float(dur_val) if (dur_val and float(dur_val) > 0) else 0.0
            if continue_ent["has_resume"]:
                p_f = float(pos_val)
                continue_btn_text = f"Продолжить с {format_time(p_f)}"
                time_text = f"{format_time(p_f)} из {format_time(dur_f)}" if dur_f > 0 else format_time(p_f)
            else:
                continue_btn_text = "Продолжить"
                time_text = f"00:00 из {format_time(dur_f)}" if dur_f > 0 else "Начало"
            show_progress = bool(continue_ent["progress_pct"] > 0 or dur_f > 0)
            ago_text = format_relative_time(c_item.get("updated_at"))

            self.continue_card.set_entry(
                title=continue_ent["display_title"],
                tooltip_title=continue_ent["tooltip_title"],
                ep_label=continue_ent["ep_label"],
                time_text=time_text,
                ago_text=ago_text,
                progress_pct=continue_ent["progress_pct"],
                show_progress=show_progress,
                continue_btn_text=continue_btn_text,
                show_episodes=show_episodes,
                poster_path=poster_path_for_key(
                    self.backend.store.data_dir,
                    str(c_item.get("info_hash") or ""),
                ),
            )
            self._continue_entry_data = c_payload
            self._continue_episodes_folder = local_folder_str
            self.continue_card.show()
        else:
            self._continue_entry_data = None
            self._continue_episodes_folder = ""
            if hasattr(self, "continue_card"):
                self.continue_card.hide()

        active_key = (
            self._current_history_key().strip().lower()
            if has_active_session and hasattr(self, "_current_history_key")
            else ""
        )

        def _is_active_entry(ent: dict[str, Any]) -> bool:
            if not active_key:
                return False
            ent_key = str(ent["item"].get("info_hash") or "").strip().lower()
            if ent_key == active_key:
                return True
            grouped = {str(k).strip().lower() for k in (ent.get("grouped_local_keys") or [])}
            return active_key in grouped

        recent_entries = [e for e in entries if e is not continue_ent and not _is_active_entry(e)]
        total_all = len(entries)
        recent_count = len(recent_entries)
        filter_kind = self._history_filter_kind
        query = self._history_search_query
        filter_active = (filter_kind != "all") or bool(query)

        filtered: list[dict[str, Any]] = []
        for ent in recent_entries:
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
            kind = ent["kind"]
            display_title = ent["display_title"]
            subtitle = ent["subtitle"]
            is_done = ent["is_done"]
            progress_pct = ent["progress_pct"]
            tooltip_title = ent["tooltip_title"]
            plain_label = f"{display_title} — {subtitle}" if subtitle else display_title

            li = QListWidgetItem(plain_label)
            li.setToolTip(tooltip_title)
            li.setSizeHint(QSize(0, 68 if (not is_done and progress_pct > 0) else 62))
            li.setData(Qt.ItemDataRole.UserRole, build_history_payload(ent))
            self.history_list.addItem(li)

            card = HistoryItemWidget(
                kind=kind,
                title=display_title,
                subtitle=subtitle,
                progress_pct=progress_pct,
                is_completed=is_done,
                tooltip_title=tooltip_title,
                status_text=ent.get("status_text", ""),
                status_kind=ent.get("status_kind", ""),
                on_select=lambda _li=li: self.history_list.setCurrentItem(_li),
                on_open=lambda _li=li: self._on_history_clicked(_li),
                on_menu=lambda gpos, _li=li: self._open_history_menu(_li, gpos),
            )
            card.setToolTip(tooltip_title)
            self.history_list.setItemWidget(li, card)

        if hasattr(self, "history_section"):
            self.history_section.setVisible(recent_count > 0)
        if hasattr(self, "history_empty_card"):
            self.history_empty_card.setVisible(total_all == 0)
        if hasattr(self, "history_filter_bar"):
            self.history_filter_bar.setVisible(total_all >= 10 or filter_active)
        no_matches = (recent_count > 0) and (len(filtered) == 0)
        if hasattr(self, "history_no_matches_lbl"):
            self.history_no_matches_lbl.setVisible(no_matches)
        if hasattr(self, "history_list"):
            self.history_list.setVisible(not no_matches)
        if hasattr(self, "history_count_lbl"):
            if filter_active and len(filtered) != recent_count:
                self.history_count_lbl.setText(f"{len(filtered)} / {recent_count}")
            else:
                self.history_count_lbl.setText(str(recent_count))

    def _open_history_entry(
        self,
        data: dict[str, Any] | None,
        force_picker: bool = False,
        start_from_zero: bool = False,
    ) -> None:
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

    def _on_history_clicked(
        self,
        item: QListWidgetItem,
        force_picker: bool = False,
        start_from_zero: bool = False,
    ) -> None:
        self._open_history_entry(
            item.data(Qt.ItemDataRole.UserRole),
            force_picker=force_picker,
            start_from_zero=start_from_zero,
        )

    def _on_continue_card_play(self) -> None:
        self._open_history_entry(self._continue_entry_data)

    def _on_continue_card_episodes(self) -> None:
        data = self._continue_entry_data
        if not data:
            return
        kind = data.get("_resolved_kind")
        if kind == "local":
            folder = self._continue_episodes_folder or str(data.get("_grouped_local_folder") or "")
            if folder:
                self._pick_local_series_episode(folder)
        elif kind in ("magnet", "torrent_file"):
            self._open_history_entry(data, force_picker=True)

    def _on_continue_card_menu(self, global_pos: QPoint) -> None:
        if not self._continue_entry_data:
            return
        self._open_history_menu_for_data(self._continue_entry_data, global_pos)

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
        if ih and not ih.lower().startswith("local:"):
            delete_managed_torrent(
                self.backend.store,
                ih,
                resume_dir=self.backend.torrent.resume_dir,
            )
        else:
            allowed = self.backend.store.get_allowed_download_roots()
            delete_managed_path(managed_p, allowed)
        self.backend.store.clear_managed_path(ih)
        self._disk_size_cache.pop(os.path.normcase(str(managed_p)), None)
        self._refresh_active_session_banner()
        self._refresh_history()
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
            delete_poster_for_key(self.backend.store.data_dir, rem_key)
            if r is not None:
                removed = r
        removed = removed or data
        if delete_files:
            managed_p = removed.get("managed_path")
            if ih and not ih.lower().startswith("local:"):
                delete_managed_torrent(
                    self.backend.store,
                    ih,
                    resume_dir=self.backend.torrent.resume_dir,
                )
                if managed_p:
                    self._disk_size_cache.pop(os.path.normcase(str(managed_p)), None)
            elif managed_p:
                allowed = self.backend.store.get_allowed_download_roots()
                delete_managed_path(Path(managed_p), allowed)
                self._disk_size_cache.pop(os.path.normcase(str(managed_p)), None)
        self._refresh_active_session_banner()
        self._refresh_history()
        self._refresh_start_footer()

    def _open_history_menu_for_data(self, data: dict[str, Any], global_pos: QPoint) -> None:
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
            self._open_history_entry(data)
        elif act_restart is not None and chosen is act_restart:
            self._open_history_entry(data, start_from_zero=True)
        elif act_pick_ep is not None and chosen is act_pick_ep:
            if grouped_folder:
                self._pick_local_series_episode(grouped_folder)
            else:
                self._open_history_entry(data, force_picker=True)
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

    def _open_history_menu(self, item: QListWidgetItem, global_pos: QPoint) -> None:
        self._open_history_menu_for_data(item.data(Qt.ItemDataRole.UserRole) or {}, global_pos)

    def _on_history_context_menu(self, pos: QPoint) -> None:
        item = self.history_list.itemAt(pos)
        if item is None:
            return
        self._open_history_menu(item, self.history_list.mapToGlobal(pos))

