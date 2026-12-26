"""Хранение настроек приложения и истории просмотра в data/state.json."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any


RESUME_MIN_SECONDS = 5.0
RESUME_END_MARGIN_SECONDS = 20.0
RESUME_COMPLETED_RATIO = 0.96
MAX_HISTORY_ENTRIES = 100


def local_history_key(path: str | Path) -> str:
    """Стабильный ключ истории для локального видеофайла."""
    resolved = str(Path(path).resolve())
    return f"local:{os.path.normcase(resolved)}"


def _normalize_history_key(key: str) -> str:
    raw = str(key or "").strip()
    if raw.lower().startswith("local:"):
        return f"local:{os.path.normcase(raw[6:])}"
    return raw.lower()


def compute_resume_position(
    position_sec: float | None,
    duration_sec: float | None = None,
    completed: bool = False,
) -> float:
    """Возвращает позицию авто-возобновления или 0.0, если видео новое/досмотренное."""
    if completed or position_sec is None:
        return 0.0
    pos = float(position_sec)
    if pos < RESUME_MIN_SECONDS:
        return 0.0
    if duration_sec is not None and float(duration_sec) > 0:
        dur = float(duration_sec)
        if pos >= max(0.0, dur - RESUME_END_MARGIN_SECONDS):
            return 0.0
        if dur >= 120.0 and (pos / dur) >= RESUME_COMPLETED_RATIO:
            return 0.0
        pos = min(pos, max(0.0, dur - 1.0))
    return round(pos, 2)


def is_position_completed(position_sec: float | None, duration_sec: float | None) -> bool:
    """Определяет, можно ли считать серию/видео досмотренными."""
    if position_sec is None or duration_sec is None:
        return False
    dur = float(duration_sec)
    pos = float(position_sec)
    if dur <= 0:
        return False
    if pos >= max(0.0, dur - RESUME_END_MARGIN_SECONDS):
        return True
    return dur >= 120.0 and (pos / dur) >= RESUME_COMPLETED_RATIO


class StateStore:
    """Атомарное файловое хранилище настроек и прогресса просмотра."""

    def __init__(self, project_root: Path, data_dir: Path | None = None, download_dir: Path | None = None) -> None:
        self.project_root = Path(project_root).resolve()
        self.data_dir = (Path(data_dir) if data_dir else self.project_root / "data").resolve()
        self.torrents_dir = (self.data_dir / "torrents").resolve()
        self.default_download_dir = (
            Path(download_dir) if download_dir else self.project_root / "downloads"
        ).resolve()
        self.state_file = self.data_dir / "state.json"

        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.default_download_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._state: dict[str, Any] = self._load()

    def _default_state(self) -> dict[str, Any]:
        return {
            "settings": {
                "download_dir": str(self.default_download_dir),
                "cleanup_on_exit": False,
                "seeding_enabled": False,
                "aniskip_enabled": False,
                "volume": 100.0,
                "muted": False,
                "window_width": 1240,
                "window_height": 740,
                "window_maximized": False,
                "window_x": None,
                "window_y": None,
                "last_open_dir": "",
                "cache_quota_gb": 0,
                "download_limit_kbps": 0,
                "upload_limit_kbps": 0,
                "preferred_audio_langs": "",
                "preferred_sub_langs": "",
            },
            "history": {},
            "managed_downloads": [],
        }

    def _load(self) -> dict[str, Any]:
        if not self.state_file.exists():
            state = self._default_state()
            self._save_dict(state)
            return state
        try:
            raw = self.state_file.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                return self._default_state()
            state = self._default_state()
            if isinstance(parsed.get("settings"), dict):
                state["settings"].update(parsed["settings"])
            if isinstance(parsed.get("history"), dict):
                state["history"] = parsed["history"]
            if isinstance(parsed.get("managed_downloads"), list):
                state["managed_downloads"] = [
                    str(p) for p in parsed["managed_downloads"] if isinstance(p, str) and p.strip()
                ]
            migrated = self._migrate_legacy_dist_paths(state)
            # Убедимся, что папка загрузок существует
            dl_dir = Path(state["settings"]["download_dir"])
            dl_dir.mkdir(parents=True, exist_ok=True)
            if migrated:
                self._save_dict(state)
            return state
        except (OSError, json.JSONDecodeError):
            return self._default_state()

    def _migrate_legacy_dist_paths(self, state: dict[str, Any]) -> bool:
        """Автоматически обновляет пути dist/TorrentVideoP -> dist/PlayTorr после переименования сборки."""
        new_root = self.default_download_dir.parent
        if new_root.name.lower() != "playtorr" or self.data_dir.parent != new_root:
            return False
        legacy_root = new_root.parent / "TorrentVideoP"
        pairs = (
            (legacy_root / "downloads", self.default_download_dir),
            (legacy_root / "data", self.data_dir),
        )

        def _remap(raw: str) -> str:
            if not raw:
                return raw
            norm_raw = os.path.normcase(str(Path(raw)))
            for old_dir, new_dir in pairs:
                norm_old = os.path.normcase(str(old_dir))
                if norm_raw == norm_old:
                    return str(new_dir)
                prefix = norm_old + os.sep
                if norm_raw.startswith(prefix):
                    rel = str(Path(raw))[len(str(old_dir)) :].lstrip("\\/")
                    return str(new_dir / rel)
            return raw

        changed = False
        cur_dl = str(state["settings"].get("download_dir") or "")
        new_dl = _remap(cur_dl)
        if new_dl != cur_dl:
            state["settings"]["download_dir"] = new_dl
            changed = True

        new_managed: list[str] = []
        for raw in state.get("managed_downloads") or []:
            mapped = _remap(str(raw))
            if mapped != raw:
                changed = True
            new_managed.append(mapped)
        if changed:
            state["managed_downloads"] = new_managed

        for entry in (state.get("history") or {}).values():
            if not isinstance(entry, dict):
                continue
            for field in ("managed_path", "torrent_file_path"):
                val = entry.get(field)
                if isinstance(val, str) and val:
                    mapped = _remap(val)
                    if mapped != val:
                        entry[field] = mapped
                        changed = True
        return changed

    def _save_dict(self, data: dict[str, Any]) -> None:
        with self._lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = self.state_file.with_name(
                f".state.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            try:
                tmp_path.write_text(
                    json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                for attempt in range(3):
                    try:
                        os.replace(tmp_path, self.state_file)
                        break
                    except PermissionError:
                        if attempt >= 2:
                            raise
                        time.sleep(0.01)
            finally:
                tmp_path.unlink(missing_ok=True)

    def _save(self) -> None:
        with self._lock:
            self._save_dict(self._state)

    def get_settings(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state["settings"])

    def update_settings(
        self,
        download_dir: str | None = None,
        cleanup_on_exit: bool | None = None,
        seeding_enabled: bool | None = None,
        aniskip_enabled: bool | None = None,
        volume: float | None = None,
        muted: bool | None = None,
        window_width: int | None = None,
        window_height: int | None = None,
        window_maximized: bool | None = None,
        window_x: int | None = None,
        window_y: int | None = None,
        last_open_dir: str | None = None,
        cache_quota_gb: int | None = None,
        download_limit_kbps: int | None = None,
        upload_limit_kbps: int | None = None,
        preferred_audio_langs: str | None = None,
        preferred_sub_langs: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if download_dir is not None and download_dir.strip():
                target = Path(download_dir.strip()).expanduser().resolve()
                target.mkdir(parents=True, exist_ok=True)
                self._state["settings"]["download_dir"] = str(target)
            if cleanup_on_exit is not None:
                self._state["settings"]["cleanup_on_exit"] = bool(cleanup_on_exit)
            if seeding_enabled is not None:
                self._state["settings"]["seeding_enabled"] = bool(seeding_enabled)
            if aniskip_enabled is not None:
                self._state["settings"]["aniskip_enabled"] = bool(aniskip_enabled)
            if volume is not None:
                self._state["settings"]["volume"] = round(max(0.0, min(130.0, float(volume))), 1)
            if muted is not None:
                self._state["settings"]["muted"] = bool(muted)
            if window_width is not None and int(window_width) >= 600:
                self._state["settings"]["window_width"] = int(window_width)
            if window_height is not None and int(window_height) >= 400:
                self._state["settings"]["window_height"] = int(window_height)
            if window_maximized is not None:
                self._state["settings"]["window_maximized"] = bool(window_maximized)
            if window_x is not None:
                self._state["settings"]["window_x"] = int(window_x)
            if window_y is not None:
                self._state["settings"]["window_y"] = int(window_y)
            if last_open_dir is not None:
                self._state["settings"]["last_open_dir"] = str(last_open_dir).strip()
            if cache_quota_gb is not None:
                self._state["settings"]["cache_quota_gb"] = max(0, int(cache_quota_gb))
            if download_limit_kbps is not None:
                self._state["settings"]["download_limit_kbps"] = max(0, int(download_limit_kbps))
            if upload_limit_kbps is not None:
                self._state["settings"]["upload_limit_kbps"] = max(0, int(upload_limit_kbps))
            if preferred_audio_langs is not None:
                self._state["settings"]["preferred_audio_langs"] = str(preferred_audio_langs).strip()
            if preferred_sub_langs is not None:
                self._state["settings"]["preferred_sub_langs"] = str(preferred_sub_langs).strip()
            self._save()
            return self.get_settings()

    def register_managed_download(self, path: str | Path, info_hash: str | None = None) -> None:
        """Регистрирует путь раздачи, который безопасно удалять при очистке кэша."""
        if not path:
            return
        with self._lock:
            resolved = str(Path(path).resolve())
            norm_new = os.path.normcase(resolved)
            managed: list[str] = list(self._state.get("managed_downloads") or [])
            changed = False
            if not any(os.path.normcase(p) == norm_new for p in managed):
                managed.append(resolved)
                self._state["managed_downloads"] = managed
                changed = True
            if info_hash:
                key = _normalize_history_key(info_hash)
                entry = self._state["history"].get(key)
                if isinstance(entry, dict) and entry.get("managed_path") != resolved:
                    entry["managed_path"] = resolved
                    changed = True
            if changed:
                self._save()

    def get_managed_downloads(self) -> list[Path]:
        """Возвращает список зарегистрированных путей загрузок."""
        with self._lock:
            result: list[Path] = []
            seen: set[str] = set()
            for raw in self._state.get("managed_downloads") or []:
                if not raw:
                    continue
                p = Path(raw)
                norm = os.path.normcase(str(p))
                if norm not in seen:
                    seen.add(norm)
                    result.append(p)
            return result

    def clear_managed_downloads(self) -> None:
        with self._lock:
            self._state["managed_downloads"] = []
            self._save()

    def remove_managed_download(self, path: str | Path) -> None:
        """Удаляет путь из managed_downloads и сбрасывает managed_path у записей истории (история сохраняется)."""
        if not path:
            return
        with self._lock:
            resolved = str(Path(path).resolve())
            norm = os.path.normcase(resolved)
            managed = [str(p) for p in (self._state.get("managed_downloads") or [])]
            new_managed = [p for p in managed if os.path.normcase(p) != norm]
            changed = len(new_managed) != len(managed)
            if changed:
                self._state["managed_downloads"] = new_managed
            for entry in self._state["history"].values():
                mp = entry.get("managed_path") if isinstance(entry, dict) else None
                if mp and os.path.normcase(str(Path(str(mp)).resolve())) == norm:
                    entry["managed_path"] = None
                    changed = True
            if changed:
                self._save()

    def _cleanup_entry_meta_files_unlocked(self, key: str) -> None:
        if key.startswith("local:"):
            return
        (self.torrents_dir / f"{key}.torrent").unlink(missing_ok=True)
        (self.data_dir / "resume" / f"{key}.fastresume").unlink(missing_ok=True)

    def _prune_history_unlocked(self) -> None:
        hist = self._state["history"]
        if len(hist) <= MAX_HISTORY_ENTRIES:
            return
        ordered = sorted(
            hist.items(),
            key=lambda kv: float((kv[1] or {}).get("updated_at", 0)),
            reverse=True,
        )
        for old_key, _ in ordered[MAX_HISTORY_ENTRIES:]:
            hist.pop(old_key, None)
            self._cleanup_entry_meta_files_unlocked(old_key)

    def remove_history_entry(self, info_hash: str) -> dict[str, Any] | None:
        """Удаляет запись из истории просмотров и возвращает удалённый словарь."""
        with self._lock:
            key = _normalize_history_key(info_hash)
            removed = self._state["history"].pop(key, None)
            if removed is not None:
                self._cleanup_entry_meta_files_unlocked(key)
                self._save()
                return dict(removed)
            return None

    def clear_managed_path(self, info_hash: str) -> None:
        """Сбрасывает managed_path у записи истории, сохраняя прогресс просмотра."""
        with self._lock:
            key = _normalize_history_key(info_hash)
            entry = self._state["history"].get(key)
            if entry is not None and entry.get("managed_path"):
                entry["managed_path"] = None
                self._save()

    def save_torrent_copy(self, info_hash: str, raw_bytes: bytes) -> Path:
        """Сохраняет копию .torrent-файла в data/torrents для повторного запуска из истории."""
        with self._lock:
            key = _normalize_history_key(info_hash)
            self.torrents_dir.mkdir(parents=True, exist_ok=True)
            target = self.torrents_dir / f"{key}.torrent"
            tmp_path = self.torrents_dir / f".{key}.{os.getpid()}.{threading.get_ident()}.torrent.tmp"
            try:
                tmp_path.write_bytes(raw_bytes)
                for attempt in range(3):
                    try:
                        os.replace(tmp_path, target)
                        break
                    except PermissionError:
                        if attempt >= 2:
                            raise
                        time.sleep(0.01)
            finally:
                tmp_path.unlink(missing_ok=True)
            return target

    def resolve_torrent_copy(self, entry: dict[str, Any]) -> Path | None:
        """Находит существующий .torrent-файл по записи истории."""
        with self._lock:
            candidates: list[str] = []
            if entry.get("torrent_file_path"):
                candidates.append(str(entry["torrent_file_path"]))
            if entry.get("info_hash") and not str(entry["info_hash"]).lower().startswith("local:"):
                candidates.append(str(self.torrents_dir / f"{_normalize_history_key(str(entry['info_hash']))}.torrent"))
            src = str(entry.get("magnet_or_source") or "")
            if src and not src.lower().startswith("magnet:") and src.lower().endswith(".torrent"):
                candidates.append(src)
            for cand in candidates:
                p = Path(cand)
                if p.is_file():
                    return p
            return None

    def get_history(self) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._state["history"].values())
            items.sort(key=lambda item: float(item.get("updated_at", 0)), reverse=True)
            return [dict(it) for it in items[:25]]

    def get_progress(self, info_hash: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._state["history"].get(_normalize_history_key(info_hash))
            return dict(entry) if entry else None

    def get_episode_progress(self, info_hash: str, episode_file_index: int) -> dict[str, Any] | None:
        """Возвращает сохранённый прогресс конкретной серии (с откатом на старый формат)."""
        with self._lock:
            entry = self._state["history"].get(_normalize_history_key(info_hash))
            if not entry:
                return None
            ep_key = str(int(episode_file_index))
            episodes = entry.get("episodes")
            if isinstance(episodes, dict) and isinstance(episodes.get(ep_key), dict):
                return dict(episodes[ep_key])
            if entry.get("episode_file_index") is not None and int(entry["episode_file_index"]) == int(episode_file_index):
                return {
                    "episode_file_index": int(episode_file_index),
                    "episode_name": entry.get("episode_name"),
                    "position_sec": entry.get("position_sec"),
                    "duration_sec": entry.get("duration_sec"),
                    "completed": bool(entry.get("completed", False)),
                    "updated_at": entry.get("updated_at"),
                }
            return None

    def get_resume_position(self, info_hash: str, episode_file_index: int | None = None) -> float:
        """Возвращает секунду для авто-продолжения (или 0.0)."""
        with self._lock:
            if episode_file_index is not None:
                ep_entry = self.get_episode_progress(info_hash, episode_file_index)
                if not ep_entry:
                    return 0.0
                return compute_resume_position(
                    ep_entry.get("position_sec"),
                    ep_entry.get("duration_sec"),
                    bool(ep_entry.get("completed", False)),
                )
            entry = self.get_progress(info_hash)
            if not entry:
                return 0.0
            return compute_resume_position(
                entry.get("position_sec"),
                entry.get("duration_sec"),
                bool(entry.get("completed", False)),
            )

    def update_progress(
        self,
        info_hash: str,
        name: str,
        episode_file_index: int | None = None,
        episode_name: str | None = None,
        position_sec: float | None = None,
        duration_sec: float | None = None,
        magnet_or_source: str | None = None,
        source_kind: str | None = None,
        torrent_file_path: str | None = None,
        audio_wish: dict[str, Any] | None = None,
        sub_wish: dict[str, Any] | str | None = None,
        completed: bool | None = None,
    ) -> dict[str, Any]:
        key = _normalize_history_key(info_hash)
        now = time.time()
        with self._lock:
            existing = dict(self._state["history"].get(key, {}))
            existing["info_hash"] = key
            if name:
                existing["name"] = name
            if magnet_or_source:
                existing["magnet_or_source"] = magnet_or_source
            if source_kind:
                existing["source_kind"] = source_kind
            elif not existing.get("source_kind"):
                src_val = str(existing.get("magnet_or_source") or "")
                if key.startswith("local:"):
                    existing["source_kind"] = "local"
                elif src_val.lower().startswith("magnet:"):
                    existing["source_kind"] = "magnet"
                elif torrent_file_path or src_val.lower().endswith(".torrent"):
                    existing["source_kind"] = "torrent_file"
            if torrent_file_path:
                existing["torrent_file_path"] = torrent_file_path
            if audio_wish is not None:
                existing["audio_wish"] = audio_wish
            if sub_wish is not None:
                existing["sub_wish"] = sub_wish

            # Перед перезаписью верхнеуровневого указателя сохраняем предыдущую серию в episodes
            # (важно для миграции старых записей state.json без поля episodes)
            prev_ep_idx = existing.get("episode_file_index")
            prev_pos = existing.get("position_sec")
            if prev_ep_idx is not None and (prev_pos is not None or existing.get("completed") is not None):
                raw_prev_eps = existing.get("episodes")
                prev_eps = dict(raw_prev_eps) if isinstance(raw_prev_eps, dict) else {}
                prev_key = str(int(prev_ep_idx))
                if prev_key not in prev_eps:
                    migrated: dict[str, Any] = {
                        "episode_file_index": int(prev_ep_idx),
                        "updated_at": existing.get("updated_at", now),
                    }
                    if existing.get("episode_name") is not None:
                        migrated["episode_name"] = existing.get("episode_name")
                    if prev_pos is not None:
                        migrated["position_sec"] = prev_pos
                    if existing.get("duration_sec") is not None:
                        migrated["duration_sec"] = existing.get("duration_sec")
                    if existing.get("completed") is not None:
                        migrated["completed"] = bool(existing.get("completed"))
                    prev_eps[prev_key] = migrated
                    existing["episodes"] = prev_eps

            # Обновляем верхнеуровневый указатель на последнюю серию и позицию
            if episode_file_index is not None:
                existing["episode_file_index"] = int(episode_file_index)
            if episode_name is not None:
                existing["episode_name"] = episode_name
            if position_sec is not None:
                existing["position_sec"] = max(0.0, round(float(position_sec), 2))
            if duration_sec is not None and duration_sec > 0:
                existing["duration_sec"] = round(float(duration_sec), 2)

            resolved_completed = completed
            if resolved_completed is None and position_sec is not None:
                eff_dur = duration_sec if (duration_sec is not None and duration_sec > 0) else existing.get("duration_sec")
                resolved_completed = is_position_completed(position_sec, eff_dur)
            if resolved_completed is not None:
                existing["completed"] = bool(resolved_completed)

            # Отдельный прогресс по каждой серии внутри раздачи
            if episode_file_index is not None and (position_sec is not None or resolved_completed is not None or episode_name is not None):
                raw_episodes = existing.get("episodes")
                episodes = dict(raw_episodes) if isinstance(raw_episodes, dict) else {}
                ep_key = str(int(episode_file_index))
                ep_data = dict(episodes.get(ep_key, {}))
                ep_data["episode_file_index"] = int(episode_file_index)
                if episode_name is not None:
                    ep_data["episode_name"] = episode_name
                if position_sec is not None:
                    ep_data["position_sec"] = max(0.0, round(float(position_sec), 2))
                if duration_sec is not None and duration_sec > 0:
                    ep_data["duration_sec"] = round(float(duration_sec), 2)
                if resolved_completed is not None:
                    ep_data["completed"] = bool(resolved_completed)
                ep_data["updated_at"] = now
                episodes[ep_key] = ep_data
                existing["episodes"] = episodes

            existing["updated_at"] = now

            self._state["history"][key] = existing
            self._prune_history_unlocked()
            self._save()
            return dict(existing)

    def get_download_dir(self) -> Path:
        with self._lock:
            path = Path(self._state["settings"]["download_dir"])
            path.mkdir(parents=True, exist_ok=True)
            return path
