"""Менеджер последовательного торрент-стриминга на базе libtorrent."""

from __future__ import annotations

import asyncio
import bisect
import logging
import os
import re
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import parse_qs, urlparse

import libtorrent as lt

from backend.mkv_index import (
    ID_CUES,
    ID_INFO,
    ID_SEEKHEAD,
    element_header_size,
    find_cues_in_tail,
    parse_cues,
    parse_info_timescale,
    parse_seekhead_entries,
    parse_segment_head,
)
from backend.mp4_index import parse_mp4_time_index

logger = logging.getLogger("playtorr.torrent")

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".webm", ".mov", ".m4v", ".ts", ".m2ts", ".wmv", ".flv"}
SUBTITLE_EXTENSIONS = {".srt", ".ass", ".ssa", ".vtt"}
AUDIO_EXTENSIONS = {".mka", ".ac3", ".eac3", ".dts", ".flac", ".aac", ".ogg", ".opus", ".mp3", ".wav"}


def match_external_audio_for_video(
    video_stem: str,
    audio_files: list[dict[str, Any]],
    total_videos: int,
) -> list[dict[str, Any]]:
    """Подбирает внешние аудиодорожки (.mka и др.) к серии по имени или номеру сезона/серии."""
    return match_subtitles_for_video(video_stem, audio_files, total_videos)


def build_network_settings(
    interface: str = "",
    listen_port: int = 6881,
    encryption_mode: str = "enabled",
) -> dict[str, Any]:
    """Формирует словарь настроек сети libtorrent (интерфейс VPN, порт и шифрование)."""
    port = max(1024, min(65535, int(listen_port or 6881)))
    iface = (interface or "").strip()
    if iface:
        listen_ifaces = f"{iface}:{port}"
        outgoing_ifaces = iface
    else:
        listen_ifaces = f"0.0.0.0:{port},[::]:{port}"
        outgoing_ifaces = ""

    mode = (encryption_mode or "enabled").strip().lower()
    if mode == "forced":
        in_pol = lt.enc_policy.pe_forced
        out_pol = lt.enc_policy.pe_forced
        enc_lvl = lt.enc_level.pe_rc4
    elif mode == "disabled":
        in_pol = lt.enc_policy.pe_disabled
        out_pol = lt.enc_policy.pe_disabled
        enc_lvl = lt.enc_level.pe_plaintext
    else:
        in_pol = lt.enc_policy.pe_enabled
        out_pol = lt.enc_policy.pe_enabled
        enc_lvl = lt.enc_level.pe_both

    return {
        "listen_interfaces": listen_ifaces,
        "outgoing_interfaces": outgoing_ifaces,
        "in_enc_policy": in_pol,
        "out_enc_policy": out_pol,
        "allowed_enc_level": enc_lvl,
    }
EPISODE_PATTERN = re.compile(r"(?:s(\d+)[ ._-]*e(\d+)|(?:ep|episode|серия)[ ._-]*(\d+))", re.IGNORECASE)
_SEASON_EP_RE = re.compile(
    r"(?:s(\d{1,2})[\s._-]*e(\d{1,3})|(?<!\d)(\d{1,2})x(\d{1,3})(?!\d))",
    re.IGNORECASE,
)
_EXPLICIT_EP_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s._\-\[\(]))(?:ep(?:isode)?|серия|e)[\s._-]*(\d{1,3})(?!\d)",
    re.IGNORECASE,
)
_ANIME_DASH_EP_RE = re.compile(
    r"(?:^|[\s._])-\s*(\d{1,3})(?:v\d+)?(?=$|[\s._\-\[\(])",
    re.IGNORECASE,
)
_ANIME_HASH_EP_RE = re.compile(r"#(\d{1,3})(?!\d)")
_BRACKETS_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)")
_TECH_TOKENS_RE = re.compile(
    r"\b(?:\d{3,4}p|4k|uhd|hdr\d*|x264|x265|h\.?264|h\.?265|hevc|av1|aac|ac3|eac3|dts|flac|\d+bit|[257]\.[01]|19\d{2}|20\d{2})\b",
    re.IGNORECASE,
)
NATURAL_SPLIT_RE = re.compile(r"(\d+)")


def decode_subtitle_bytes(raw: bytes) -> str:
    """Надёжно декодирует байты субтитров с проверкой BOM, эвристикой UTF-16, UTF-8 и CP1251."""
    if not raw:
        return ""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return raw.decode("utf-32", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")

    # Эвристика UTF-16 без BOM: много нулевых байтов на чётных или нечётных позициях
    if len(raw) >= 4 and len(raw) % 2 == 0:
        sample = raw[: min(len(raw), 512)]
        half = max(1, len(sample) // 2)
        even_zeros = sample[0::2].count(0)
        odd_zeros = sample[1::2].count(0)
        if odd_zeros / half > 0.35 and even_zeros / half < 0.05:
            try:
                return raw.decode("utf-16-le")
            except UnicodeDecodeError:
                pass
        elif even_zeros / half > 0.35 and odd_zeros / half < 0.05:
            try:
                return raw.decode("utf-16-be")
            except UnicodeDecodeError:
                pass

    for enc in ("utf-8", "cp1251", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def extract_episode_key(stem: str) -> tuple[int | None, int] | None:
    """Извлекает числовой ключ (season, episode) из имени видео или субтитров."""
    text = str(stem or "").strip()
    if not text:
        return None
    m_se = _SEASON_EP_RE.search(text)
    if m_se:
        if m_se.group(1) is not None:
            return int(m_se.group(1)), int(m_se.group(2))
        return int(m_se.group(3)), int(m_se.group(4))

    cleaned = _BRACKETS_RE.sub(" ", text)
    cleaned = _TECH_TOKENS_RE.sub(" ", cleaned)

    m_ep = _EXPLICIT_EP_RE.search(cleaned)
    if m_ep:
        return None, int(m_ep.group(1))

    m_dash = _ANIME_DASH_EP_RE.search(cleaned)
    if m_dash:
        return None, int(m_dash.group(1))

    m_hash = _ANIME_HASH_EP_RE.search(cleaned)
    if m_hash:
        return None, int(m_hash.group(1))

    return None


def match_subtitles_for_video(
    video_stem: str,
    subs: list[dict[str, Any]],
    total_videos: int,
) -> list[dict[str, Any]]:
    """Подбирает субтитры для видеофайла по имени или числовому номеру сезона/серии."""
    matched: list[dict[str, Any]] = []
    v_stem = str(video_stem or "")
    v_stem_lower = v_stem.lower()
    v_key = extract_episode_key(v_stem)

    for sub in subs:
        s_stem = str(sub.get("stem") or "")
        s_stem_lower = s_stem.lower()
        if total_videos == 1:
            matched.append(sub)
            continue
        if (
            s_stem_lower == v_stem_lower
            or s_stem_lower.startswith(v_stem_lower + ".")
            or s_stem_lower.startswith(v_stem_lower + "_")
            or s_stem_lower.startswith(v_stem_lower + "-")
            or s_stem_lower.startswith(v_stem_lower + " ")
        ):
            matched.append(sub)
            continue
        if v_key is not None:
            s_key = extract_episode_key(s_stem)
            if s_key is not None:
                v_season, v_ep = v_key
                s_season, s_ep = s_key
                if v_ep == s_ep and (
                    v_season == s_season or v_season is None or s_season is None
                ):
                    matched.append(sub)
    return matched

DHT_ROUTERS = [
    ("router.bittorrent.com", 6881),
    ("dht.transmissionbt.com", 6881),
    ("router.utorrent.com", 6881),
    ("dht.aelitis.com", 6881),
]

DEFAULT_PUBLIC_TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://tracker.torrent.eu.org:451/announce",
]

PIECE_CACHE_MAX_BYTES = 64 * 1024 * 1024
PIECE_CACHE_MIN_ITEMS = 2
STREAM_CHUNK_SIZE = 512 * 1024
UPLOAD_LIMIT_WHILE_DOWNLOADING = 256 * 1024


def _natural_key(text: str) -> list[Any]:
    parts = NATURAL_SPLIT_RE.split(text.lower())
    return [int(p) if p.isdigit() else p for p in parts]


def _extract_best_hash(info_hashes: Any) -> str:
    """Извлекает стабильный hex info_hash для BitTorrent v1/v2/hybrid."""
    try:
        if info_hashes is not None:
            if hasattr(info_hashes, "has_v1") and info_hashes.has_v1():
                val = str(info_hashes.v1).strip().lower()
                if val and val != "0" * len(val):
                    return val
            if hasattr(info_hashes, "has_v2") and info_hashes.has_v2():
                val = str(info_hashes.v2).strip().lower()
                if val and val != "0" * len(val):
                    return val
    except Exception:
        pass
    return ""


def _extract_info_hash(handle: lt.torrent_handle) -> str:
    try:
        if hasattr(handle, "info_hashes"):
            best = _extract_best_hash(handle.info_hashes())
            if best:
                return best
    except Exception:
        pass
    try:
        ih = str(handle.info_hash()).strip().lower()
        if ih and ih != "0" * len(ih):
            return ih
    except Exception:
        pass
    status = handle.status()
    return str(status.info_hash).lower()


def extract_info_hash_from_magnet(magnet_uri: str) -> str | None:
    """Извлекает info_hash (v1 или v2) из magnet-ссылки без запуска загрузки."""
    try:
        params = lt.parse_magnet_uri((magnet_uri or "").strip())
        if hasattr(params, "info_hashes"):
            best = _extract_best_hash(params.info_hashes)
            if best:
                return best
        ih = str(params.info_hash).strip().lower()
        if ih and ih != "0" * len(ih):
            return ih
    except Exception:
        pass
    return None


def extract_info_hash_from_torrent_bytes(raw_bytes: bytes) -> str | None:
    """Извлекает info_hash (v1 или v2) из содержимого .torrent-файла."""
    if not raw_bytes:
        return None
    try:
        decoded = lt.bdecode(raw_bytes)
        if not decoded:
            return None
        ti = lt.torrent_info(decoded)
        if hasattr(ti, "info_hashes"):
            best = _extract_best_hash(ti.info_hashes())
            if best:
                return best
        ih = str(ti.info_hash()).strip().lower()
        return ih if ih and ih != "0" * len(ih) else None
    except Exception:
        return None


def inspect_torrent_files(raw_bytes: bytes) -> dict[str, Any] | None:
    """Разбирает .torrent и возвращает info_hash, имя и отсортированный список видеофайлов."""
    if not raw_bytes:
        return None
    try:
        decoded = lt.bdecode(raw_bytes)
        if not decoded:
            return None
        ti = lt.torrent_info(decoded)
        ih = ""
        if hasattr(ti, "info_hashes"):
            ih = _extract_best_hash(ti.info_hashes()) or ""
        if not ih:
            raw_ih = str(ti.info_hash()).strip().lower()
            ih = raw_ih if raw_ih and raw_ih != "0" * len(raw_ih) else ""
        fs = ti.files()
        raw_videos: list[dict[str, Any]] = []
        for idx in range(fs.num_files()):
            rel_path = fs.file_path(idx).replace("\\", "/")
            size = int(fs.file_size(idx))
            name = Path(rel_path).name
            if Path(name).suffix.lower() in VIDEO_EXTENSIONS:
                raw_videos.append(
                    {
                        "file_index": idx,
                        "rel_path": rel_path,
                        "name": name,
                        "size": size,
                    }
                )
        max_video_size = max((v["size"] for v in raw_videos), default=0)
        if max_video_size >= 100 * 1024 * 1024:
            junk_re = re.compile(r"\b(sample|trailer|ncop|nced)\b", re.IGNORECASE)
            filtered = [
                v for v in raw_videos
                if not (
                    junk_re.search(v["name"])
                    and v["size"] < 150 * 1024 * 1024
                    and v["size"] < max_video_size * 0.15
                )
            ]
            if filtered:
                raw_videos = filtered
        raw_videos.sort(key=lambda item: _natural_key(item["rel_path"]))
        for ep_idx, video in enumerate(raw_videos):
            video["index"] = ep_idx
        return {
            "info_hash": ih or None,
            "name": ti.name() or "",
            "episodes": raw_videos,
        }
    except Exception:
        return None


def _parse_magnet_peers(magnet_uri: str) -> list[tuple[str, int]]:
    """Извлекает необязательные локальные пиры x.pe из magnet-ссылки."""
    peers: list[tuple[str, int]] = []
    try:
        parsed = urlparse(magnet_uri)
        params = parse_qs(parsed.query)
        for value in params.get("x.pe", []):
            if ":" in value:
                host, port_str = value.rsplit(":", 1)
                host = host.strip("[]")
                try:
                    peers.append((host, int(port_str)))
                except ValueError:
                    continue
    except Exception:
        pass
    return peers


class TorrentManager:
    """Управляет одной активной раздачей с последовательной загрузкой по сериям."""

    def __init__(
        self,
        download_dir: Path,
        resume_dir: Path | None = None,
        on_download_path: Any = None,
        on_quota_tick: Any = None,
    ) -> None:
        self.download_dir = Path(download_dir).resolve()
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.resume_dir: Path | None = Path(resume_dir).resolve() if resume_dir else None
        if self.resume_dir is not None:
            self.resume_dir.mkdir(parents=True, exist_ok=True)
        self._on_download_path = on_download_path
        self._on_quota_tick = on_quota_tick
        self._last_quota_check_at: float = time.monotonic()
        self._last_resume_save_at: float = 0.0
        self._resume_save_event: asyncio.Event | None = None
        self._removed_event: asyncio.Event | None = None
        self._removed_wait_hash: str | None = None
        self._last_partfile_recovery: float = 0.0
        self._partfile_recoveries: int = 0

        settings = {
            "listen_interfaces": "0.0.0.0:6881,[::]:6881",
            "listen_system_port_fallback": True,
            "enable_dht": True,
            "enable_lsd": True,
            "enable_upnp": True,
            "enable_natpmp": True,
            "prioritize_partial_pieces": True,
            "initial_picker_threshold": 0,
            "alert_mask": (
                lt.alert.category_t.status_notification
                | lt.alert.category_t.error_notification
                | lt.alert.category_t.storage_notification
            ),
        }
        self._session = lt.session(settings)
        for host, port in DHT_ROUTERS:
            try:
                self._session.add_dht_router(host, port)
            except Exception:
                pass

        self._handle: lt.torrent_handle | None = None
        self._info_hash: str | None = None
        self._torrent_info: lt.torrent_info | None = None
        self._source_label: str = ""
        self._save_path: Path = self.download_dir
        self._error_message: str | None = None

        self._episodes: list[dict[str, Any]] = []
        self._subtitle_files: list[dict[str, Any]] = []
        self._audio_files: list[dict[str, Any]] = []
        self._full_download_files: set[int] = set()
        self._active_episode_index: int | None = None
        self._active_file_index: int | None = None
        self._active_first_piece: int = 0
        self._active_last_piece: int = 0
        self._head_end_piece: int = 0
        self._tail_start_piece: int = 0
        self._cursor_piece: int = 0
        self._open_pieces: dict[int, int] = {}
        self._deadline_pieces: set[int] = set()
        self._pinned_pieces: dict[int, int] = {}
        self._preferred_file_index: int | None = None
        self._auto_select_on_metadata: bool = True
        self._last_window_update: float = 0.0
        self._seeding_enabled: bool = False
        self._download_limit_bps: int = 0
        self._upload_limit_bps: int = 0
        self._current_download_limit: int | None = None
        self._current_upload_limit: int | None = None
        self._uploads_blocked: bool = False
        self._prefetch_active_episode_index: int | None = None
        self._metadata_ready_event = asyncio.Event()
        self._metadata_processed: bool = False

        # Ожидающие чтения кусков: (info_hash, piece_index) -> list[Future]
        self._pending_reads: dict[tuple[str, int], list[asyncio.Future[bytes]]] = {}
        # LRU-кэш прочитанных кусков в RAM с лимитом в байтах
        self._piece_cache: OrderedDict[tuple[str, int], bytes] = OrderedDict()
        self._piece_cache_bytes: int = 0
        # Поколение активного потока воспроизведения (отсекает старые Range-запросы при перемотке)
        self._stream_generation: int = 0
        # Индекс «время -> байт» из Cues MKV / moov MP4: file_index -> (времена, офсеты)
        self._time_index: dict[int, tuple[list[float], list[int]]] = {}
        self._time_index_busy: set[int] = set()
        self._pending_seek_time: tuple[int, float] | None = None

        self._tasks: list[asyncio.Task[Any]] = []
        self._running = False

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._tasks = [
            asyncio.create_task(self._alert_loop(), name="lt_alert_loop"),
            asyncio.create_task(self._maintenance_loop(), name="lt_maintenance_loop"),
        ]

    async def stop(self) -> None:
        if self._handle and self._handle.is_valid():
            try:
                await self.save_resume_data_now(timeout=2.0)
            except Exception as exc:
                logger.debug("Не удалось сохранить fastresume при остановке: %s", exc)
        self._running = False
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._tasks.clear()
        self._cancel_pending_reads("Сессия остановлена")
        if self._handle and self._handle.is_valid():
            try:
                self._session.remove_torrent(self._handle)
            except Exception:
                pass
        self._handle = None

    def _resume_path(self, info_hash: str) -> Path | None:
        if self.resume_dir is None or not info_hash:
            return None
        return self.resume_dir / f"{info_hash.lower()}.fastresume"

    def _write_resume_buf(self, info_hash: str, buf: bytes) -> None:
        target = self._resume_path(info_hash)
        if target is None or not buf:
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".fastresume.tmp")
            tmp.write_bytes(buf)
            os.replace(tmp, target)
            logger.debug("Сохранён fastresume: %s (%d байт)", target.name, len(buf))
        except Exception as exc:
            logger.warning("Не удалось записать fastresume %s: %s", target, exc)

    def _load_resume_params(self, info_hash: str | None) -> lt.add_torrent_params | None:
        if not info_hash:
            return None
        path = self._resume_path(info_hash)
        if path is None or not path.is_file():
            return None
        try:
            raw = path.read_bytes()
            if not raw:
                return None
            return lt.read_resume_data(raw)
        except Exception as exc:
            logger.warning("Не удалось прочитать fastresume %s: %s", path, exc)
            return None

    def clear_resume_data(self) -> None:
        if self.resume_dir is None or not self.resume_dir.is_dir():
            return
        for p in self.resume_dir.glob("*.fastresume"):
            try:
                p.unlink(missing_ok=True)
            except Exception:
                pass

    def request_resume_save(self, flush: bool = False) -> bool:
        if self.resume_dir is None or not self._handle or not self._handle.is_valid():
            return False
        try:
            st = self._handle.status()
            if not st.has_metadata:
                return False
            if st.state in (
                lt.torrent_status.checking_files,
                lt.torrent_status.checking_resume_data,
            ):
                return False
            flags = lt.save_resume_flags_t.save_info_dict
            if flush:
                flags |= lt.save_resume_flags_t.flush_disk_cache
            else:
                flags |= lt.save_resume_flags_t.only_if_modified
            self._handle.save_resume_data(flags)
            self._last_resume_save_at = time.monotonic()
            return True
        except Exception as exc:
            logger.debug("Ошибка запроса save_resume_data: %s", exc)
            return False

    async def save_resume_data_now(self, timeout: float = 2.0) -> bool:
        if not self._running:
            return False
        ev = asyncio.Event()
        self._resume_save_event = ev
        try:
            if not self.request_resume_save(flush=True):
                return False
            await asyncio.wait_for(ev.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            if self._resume_save_event is ev:
                self._resume_save_event = None

    async def _wait_resume_check(self, timeout: float = 2.5) -> None:
        if not self._handle or not self._handle.is_valid():
            return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                st = self._handle.status()
                if st.state != lt.torrent_status.checking_resume_data:
                    return
            except Exception:
                return
            await asyncio.sleep(0.015)

    def set_download_dir(self, new_dir: Path) -> None:
        self.download_dir = Path(new_dir).resolve()
        self.download_dir.mkdir(parents=True, exist_ok=True)

    def _register_torrent_root(self) -> None:
        """Регистрирует корневую папку/файл и полный список файлов раздачи для безопасной очистки кэша."""
        if self._on_download_path is None or not self._torrent_info or not self._info_hash:
            return
        try:
            fs = self._torrent_info.files()
            num_files = int(fs.num_files())
            if num_files <= 0:
                return
            first_rel = fs.file_path(0).replace("\\", "/")
            top = first_rel.split("/", 1)[0]
            if not top or top in (".", ".."):
                return
            root_path = (self._save_path / top).resolve()
            file_paths = [
                (self._save_path / fs.file_path(i).replace("\\", "/")).resolve()
                for i in range(num_files)
            ]
            try:
                self._on_download_path(self._info_hash, root_path, file_paths, self._save_path)
            except TypeError:
                self._on_download_path(self._info_hash, root_path)
        except Exception:
            pass

    def _apply_max_uploads(self, blocked: bool) -> None:
        if not self._handle or not self._handle.is_valid():
            return
        if self._uploads_blocked == blocked:
            return
        try:
            if hasattr(self._handle, "set_max_uploads"):
                self._handle.set_max_uploads(0 if blocked else -1)
            self._uploads_blocked = blocked
        except Exception:
            pass

    def _apply_download_rate_limit(self, limit_bps: int) -> None:
        limit_val = max(0, int(limit_bps))
        if self._current_download_limit != limit_val:
            self._session.apply_settings({"download_rate_limit": limit_val})
            self._current_download_limit = limit_val

    def _apply_upload_rate_limit(self, limit_bps: int) -> None:
        limit_val = max(0, int(limit_bps))
        if self._current_upload_limit != limit_val:
            self._session.apply_settings({"upload_rate_limit": limit_val})
            self._current_upload_limit = limit_val

    def _effective_download_upload_limit(self) -> int:
        if self._upload_limit_bps > 0:
            return min(UPLOAD_LIMIT_WHILE_DOWNLOADING, self._upload_limit_bps)
        return UPLOAD_LIMIT_WHILE_DOWNLOADING

    def set_network_settings(
        self,
        interface: str = "",
        listen_port: int = 6881,
        encryption_mode: str = "enabled",
    ) -> None:
        """Динамически применяет настройки сетевого интерфейса (VPN), порта и шифрования."""
        try:
            self._session.apply_settings(
                build_network_settings(
                    interface=interface,
                    listen_port=listen_port,
                    encryption_mode=encryption_mode,
                )
            )
        except Exception as exc:
            logger.warning("Не удалось применить сетевые настройки libtorrent: %s", exc)

    def set_full_download_files(self, file_indices: list[int]) -> list[int]:
        """Помечает выбранные файлы для полного фонового скачивания («скачать сезон на потом»)."""
        valid: set[int] = set()
        if self._torrent_info:
            num_files = int(self._torrent_info.files().num_files())
            for fi in file_indices:
                idx = int(fi)
                if 0 <= idx < num_files:
                    valid.add(idx)
        else:
            valid = {int(fi) for fi in file_indices if int(fi) >= 0}
        self._full_download_files = valid
        if self._handle and self._handle.is_valid() and self._torrent_info:
            for fi in valid:
                try:
                    if self._handle.file_priority(fi) == 0:
                        self._handle.file_priority(fi, 1)
                except Exception:
                    continue
            if self._active_file_index is not None:
                self._apply_sliding_window(self._cursor_piece, force_clear=False)
        return sorted(valid)

    def get_full_download_files(self) -> list[int]:
        return sorted(self._full_download_files)

    def pin_audio_file(self, file_index: int) -> None:
        """Выставляет фоновый приоритет для внешнего аудиофайла при подключении."""
        if not self._handle or not self._handle.is_valid() or not self._torrent_info:
            return
        try:
            num_files = int(self._torrent_info.files().num_files())
            fi = int(file_index)
            if 0 <= fi < num_files and self._handle.file_priority(fi) == 0:
                self._handle.file_priority(fi, 1)
        except Exception:
            pass

    def get_episode_audio_files(self, episode_index: int | None = None) -> list[dict[str, Any]]:
        """Возвращает внешние аудиофайлы (.mka и др.), сопоставленные с серией."""
        idx = self._active_episode_index if episode_index is None else episode_index
        if idx is None or not (0 <= idx < len(self._episodes)):
            return []
        return list(self._episodes[idx].get("audio_files") or [])

    def set_speed_limits(self, download_kbps: int, upload_kbps: int) -> None:
        """Задаёт лимиты скорости скачивания/отдачи (КБ/с, 0 = без лимита)."""
        self._download_limit_bps = max(0, int(download_kbps)) * 1024
        self._upload_limit_bps = max(0, int(upload_kbps)) * 1024
        try:
            self._apply_download_rate_limit(self._download_limit_bps)
            self._sync_upload_limit(bool(self._open_pieces))
        except Exception:
            pass

    def set_seeding_enabled(self, enabled: bool) -> None:
        self._seeding_enabled = bool(enabled)
        try:
            if self._seeding_enabled:
                self._apply_upload_rate_limit(self._upload_limit_bps)
                self._apply_max_uploads(False)
            elif not self._open_pieces:
                self._apply_upload_rate_limit(1024)
                self._apply_max_uploads(True)
            else:
                self._apply_upload_rate_limit(self._effective_download_upload_limit())
                self._apply_max_uploads(False)
        except Exception:
            pass

    def _sync_upload_limit(self, has_active_downloads: bool) -> None:
        try:
            if self._seeding_enabled:
                self._apply_upload_rate_limit(self._upload_limit_bps)
                self._apply_max_uploads(False)
            elif has_active_downloads:
                self._apply_upload_rate_limit(self._effective_download_upload_limit())
                self._apply_max_uploads(False)
            else:
                self._apply_upload_rate_limit(1024)
                self._apply_max_uploads(True)
        except Exception:
            pass

    def _cancel_pending_reads(self, reason: str) -> None:
        for futures in self._pending_reads.values():
            for fut in futures:
                if not fut.done():
                    fut.set_exception(RuntimeError(reason))
        self._pending_reads.clear()

    def _cache_put(self, info_hash: str, piece: int, data: bytes) -> None:
        key = (info_hash, piece)
        prev = self._piece_cache.pop(key, None)
        if prev is not None:
            self._piece_cache_bytes -= len(prev)
        self._piece_cache[key] = data
        self._piece_cache_bytes += len(data)
        self._piece_cache.move_to_end(key)
        while (
            self._piece_cache_bytes > PIECE_CACHE_MAX_BYTES
            and len(self._piece_cache) > PIECE_CACHE_MIN_ITEMS
        ):
            _, removed = self._piece_cache.popitem(last=False)
            self._piece_cache_bytes -= len(removed)

    def _cache_get(self, info_hash: str, piece: int) -> bytes | None:
        key = (info_hash, piece)
        data = self._piece_cache.get(key)
        if data is not None:
            self._piece_cache.move_to_end(key)
        return data

    async def _alert_loop(self) -> None:
        while self._running:
            try:
                alerts = self._session.pop_alerts()
                for alert in alerts:
                    if isinstance(alert, lt.read_piece_alert):
                        ih = _extract_info_hash(alert.handle)
                        key = (ih, int(alert.piece))
                        futures = self._pending_reads.pop(key, [])
                        if alert.error.value() != 0:
                            err = RuntimeError(f"Ошибка чтения куска {alert.piece}: {alert.error.message()}")
                            for fut in futures:
                                if not fut.done():
                                    fut.set_exception(err)
                        else:
                            data = bytes(alert.buffer)
                            self._cache_put(ih, int(alert.piece), data)
                            for fut in futures:
                                if not fut.done():
                                    fut.set_result(data)
                    elif isinstance(alert, lt.metadata_received_alert):
                        if self._handle and alert.handle == self._handle and not self._metadata_processed:
                            await self._on_metadata_ready(preferred_file_index=self._preferred_file_index)
                    elif isinstance(alert, lt.save_resume_data_alert):
                        ih = _extract_info_hash(alert.handle)
                        try:
                            buf = bytes(lt.write_resume_data_buf(alert.params))
                            self._write_resume_buf(ih, buf)
                        except Exception as exc:
                            logger.warning("Ошибка сериализации fastresume: %s", exc)
                        if self._resume_save_event is not None:
                            self._resume_save_event.set()
                    elif isinstance(alert, lt.save_resume_data_failed_alert):
                        logger.debug("save_resume_data_failed: %s", alert.error.message())
                        if self._resume_save_event is not None:
                            self._resume_save_event.set()
                    elif isinstance(alert, lt.torrent_removed_alert):
                        if self._removed_event is not None:
                            self._removed_event.set()
                    elif isinstance(alert, lt.torrent_error_alert):
                        if self._handle and alert.handle == self._handle:
                            msg = alert.error.message()
                            logger.warning("Ошибка торрента: %s", msg)
                            now_m = time.monotonic()
                            if (
                                "part file" in msg.lower()
                                and self._partfile_recoveries < 5
                                and (now_m - self._last_partfile_recovery) >= 3.0
                            ):
                                self._last_partfile_recovery = now_m
                                self._partfile_recoveries += 1
                                try:
                                    self._error_message = None
                                    self._handle.clear_error()
                                    if self._active_file_index is not None:
                                        self._handle.file_priority(self._active_file_index, 1)
                                    self._apply_sliding_window(self._cursor_piece, force_clear=True)
                                    self._handle.resume()
                                    logger.info("Авто-восстановление торрента после partfile-ошибки (#%d)", self._partfile_recoveries)
                                except Exception as exc:
                                    logger.warning("Не удалось восстановить торрент: %s", exc)
                                    self._error_message = msg
                            else:
                                self._error_message = msg
            except Exception as exc:
                logger.debug("Исключение в _alert_loop: %s", exc)
            await asyncio.sleep(0.05)

    async def _maintenance_loop(self) -> None:
        while self._running:
            try:
                if self._handle and self._handle.is_valid():
                    status = self._handle.status()
                    if status.has_metadata and not self._metadata_processed:
                        await self._on_metadata_ready(preferred_file_index=self._preferred_file_index)
                    elif self._metadata_processed and self._active_file_index is not None:
                        # Регулярно подвигаем скользящее окно вперёд от текущего курсора
                        self._apply_sliding_window(self._cursor_piece, force_clear=False)
                        # Рано строим индекс время->байт, как только готовы head и tail куски
                        fi = self._active_file_index
                        if fi not in self._time_index and fi not in self._time_index_busy:
                            head_ok = all(
                                self._handle.have_piece(p)
                                for p in range(self._active_first_piece, self._head_end_piece + 1)
                            )
                            tail_ok = all(
                                self._handle.have_piece(p)
                                for p in range(self._tail_start_piece, self._active_last_piece + 1)
                            )
                            if head_ok and tail_ok:
                                asyncio.create_task(self.ensure_time_index(fi))
                        # Периодически сохраняем fastresume (раз в 15 секунд)
                        if (
                            self.resume_dir is not None
                            and time.monotonic() - self._last_resume_save_at >= 15.0
                            and status.state
                            not in (
                                lt.torrent_status.checking_files,
                                lt.torrent_status.checking_resume_data,
                            )
                        ):
                            try:
                                if self._handle.need_save_resume_data():
                                    self.request_resume_save(flush=False)
                            except Exception:
                                pass
                        # Периодическая проверка дисковой квоты во время активной закачки (раз в 45 секунд)
                        if (
                            self._on_quota_tick is not None
                            and (status.download_rate > 0 or bool(self._open_pieces))
                            and time.monotonic() - self._last_quota_check_at >= 45.0
                        ):
                            self._last_quota_check_at = time.monotonic()
                            try:
                                self._on_quota_tick(self._info_hash)
                            except Exception:
                                pass
            except Exception as exc:
                logger.debug("Исключение в _maintenance_loop: %s", exc)
            await asyncio.sleep(0.25)

    async def _remove_active_torrent_async(self) -> None:
        old_handle = self._handle
        old_hash = self._info_hash
        self._cancel_pending_reads("Переключение на другую раздачу")
        self._piece_cache.clear()
        self._piece_cache_bytes = 0
        self._time_index.clear()
        self._time_index_busy.clear()
        self._pending_seek_time = None
        self._stream_generation += 1
        if old_handle and old_handle.is_valid():
            ev = asyncio.Event()
            self._removed_event = ev
            self._removed_wait_hash = old_hash
            try:
                self._session.remove_torrent(old_handle)
                await asyncio.wait_for(ev.wait(), timeout=1.5)
            except (asyncio.TimeoutError, Exception) as exc:
                logger.debug("Ожидание torrent_removed_alert: %s", exc)
            finally:
                if self._removed_event is ev:
                    self._removed_event = None
                    self._removed_wait_hash = None
        self._clear_active_state()

    def _clear_active_state(self) -> None:
        self._handle = None
        self._info_hash = None
        self._torrent_info = None
        self._error_message = None
        self._episodes = []
        self._subtitle_files = []
        self._audio_files = []
        self._full_download_files = set()
        self._active_episode_index = None
        self._active_file_index = None
        self._active_first_piece = 0
        self._active_last_piece = 0
        self._head_end_piece = 0
        self._tail_start_piece = 0
        self._cursor_piece = 0
        self._open_pieces.clear()
        self._deadline_pieces.clear()
        self._pinned_pieces.clear()
        self._preferred_file_index = None
        self._auto_select_on_metadata = True
        self._prefetch_active_episode_index = None
        self._uploads_blocked = False
        self._metadata_processed = False
        self._metadata_ready_event = asyncio.Event()

    def _clear_active_torrent(self) -> None:
        self._cancel_pending_reads("Переключение на другую раздачу")
        self._piece_cache.clear()
        self._piece_cache_bytes = 0
        self._time_index.clear()
        self._time_index_busy.clear()
        self._pending_seek_time = None
        self._stream_generation += 1
        if self._handle and self._handle.is_valid():
            try:
                self._session.remove_torrent(self._handle)
            except Exception as exc:
                logger.debug("Не удалось удалить предыдущий торрент: %s", exc)
        self._clear_active_state()

    async def stop_active_torrent(self) -> None:
        """Сохраняет fastresume и полностью останавливает текущую раздачу (кнопка «Остановить»)."""
        await self.save_resume_data_now(timeout=1.5)
        await self._remove_active_torrent_async()

    def _reuse_active_torrent_if_same(self, info_hash: str | None, preferred_file_index: int | None) -> bool:
        if not info_hash or not self._handle or not self._handle.is_valid():
            return False
        if self._info_hash != info_hash.lower() or not self._metadata_processed:
            return False
        try:
            st = self._handle.status()
            if st.errc.value() != 0 or (st.flags & lt.torrent_flags.paused):
                self._error_message = None
                self._handle.clear_error()
                self._handle.resume()
        except Exception:
            pass
        if preferred_file_index is not None:
            for ep in self._episodes:
                if int(ep["file_index"]) == int(preferred_file_index):
                    if int(ep["index"]) != self._active_episode_index:
                        self.select_episode(int(ep["index"]))
                    break
        return True

    async def add_magnet(
        self,
        magnet_uri: str,
        preferred_file_index: int | None = None,
        auto_select: bool = True,
    ) -> dict[str, Any]:
        magnet_uri = magnet_uri.strip()
        if not magnet_uri.lower().startswith("magnet:"):
            raise ValueError("Ссылка должна начинаться с magnet:")

        ih = extract_info_hash_from_magnet(magnet_uri)
        if self._reuse_active_torrent_if_same(ih, preferred_file_index):
            return self.get_status()

        await self.save_resume_data_now(timeout=1.5)
        await self._remove_active_torrent_async()
        self._preferred_file_index = preferred_file_index
        self._auto_select_on_metadata = bool(auto_select)

        resume_params = self._load_resume_params(ih)
        used_fastresume = False
        if resume_params is not None and resume_params.ti is not None:
            params = resume_params
            used_fastresume = True
        else:
            params = lt.parse_magnet_uri(magnet_uri)
            try:
                if not list(params.trackers):
                    params.trackers = list(DEFAULT_PUBLIC_TRACKERS)
            except Exception:
                pass

        params.save_path = str(self.download_dir)
        params.flags |= lt.torrent_flags.sequential_download | lt.torrent_flags.default_dont_download
        params.flags &= ~(lt.torrent_flags.paused | lt.torrent_flags.auto_managed)
        self._save_path = self.download_dir
        self._source_label = magnet_uri

        self._handle = self._session.add_torrent(params)
        self._info_hash = _extract_info_hash(self._handle)
        if used_fastresume:
            await self._wait_resume_check()
        try:
            st_init = self._handle.status()
            if st_init.errc.value() != 0 or (st_init.flags & lt.torrent_flags.paused):
                self._error_message = None
                self._handle.clear_error()
                self._handle.resume()
        except Exception:
            pass

        # Подключаем локальных пиров, если указаны через x.pe
        for host, port in _parse_magnet_peers(magnet_uri):
            try:
                self._handle.connect_peer((host, port))
            except Exception:
                pass

        # Если метаданные уже доступны сразу, обработаем их
        if self._handle.status().has_metadata:
            await self._on_metadata_ready(preferred_file_index=preferred_file_index)

        return self.get_status()

    async def add_torrent_bytes(
        self,
        raw_bytes: bytes,
        source_name: str = "file.torrent",
        extra_peers: list[tuple[str, int]] | None = None,
        preferred_file_index: int | None = None,
    ) -> dict[str, Any]:
        if not raw_bytes:
            raise ValueError("Пустой .torrent файл")

        decoded = lt.bdecode(raw_bytes)
        if not decoded:
            raise ValueError("Не удалось разобрать .torrent файл")

        ti = lt.torrent_info(decoded)
        ih = extract_info_hash_from_torrent_bytes(raw_bytes)
        if self._reuse_active_torrent_if_same(ih, preferred_file_index):
            return self.get_status()

        await self.save_resume_data_now(timeout=1.5)
        await self._remove_active_torrent_async()
        self._preferred_file_index = preferred_file_index

        resume_params = self._load_resume_params(ih)
        used_fastresume = False
        if resume_params is not None:
            params = resume_params
            used_fastresume = True
        else:
            params = lt.add_torrent_params()
        params.ti = ti
        params.save_path = str(self.download_dir)
        params.flags |= lt.torrent_flags.sequential_download | lt.torrent_flags.default_dont_download
        params.flags &= ~(lt.torrent_flags.paused | lt.torrent_flags.auto_managed)
        self._save_path = self.download_dir
        self._source_label = source_name

        self._handle = self._session.add_torrent(params)
        self._info_hash = _extract_info_hash(self._handle)
        self._torrent_info = ti
        if used_fastresume:
            await self._wait_resume_check()
        try:
            st_init = self._handle.status()
            if st_init.errc.value() != 0 or (st_init.flags & lt.torrent_flags.paused):
                self._error_message = None
                self._handle.clear_error()
                self._handle.resume()
        except Exception:
            pass

        await self._on_metadata_ready(preferred_file_index=preferred_file_index)

        if extra_peers:
            for host, port in extra_peers:
                try:
                    self._handle.connect_peer((host, port))
                except Exception:
                    pass

        return self.get_status()

    def connect_peer(self, host: str, port: int) -> None:
        if self._handle and self._handle.is_valid():
            self._handle.connect_peer((host, int(port)))

    async def _on_metadata_ready(self, preferred_file_index: int | None = None) -> None:
        if not self._handle or not self._handle.is_valid() or self._metadata_processed:
            return
        ti = self._handle.torrent_file()
        if ti is None:
            return

        self._torrent_info = ti
        self._metadata_processed = True
        fs = ti.files()

        raw_videos: list[dict[str, Any]] = []
        raw_subs: list[dict[str, Any]] = []
        raw_audio: list[dict[str, Any]] = []

        for idx in range(fs.num_files()):
            rel_path = fs.file_path(idx).replace("\\", "/")
            size = int(fs.file_size(idx))
            name = Path(rel_path).name
            ext = Path(name).suffix.lower()

            if ext in VIDEO_EXTENSIONS:
                raw_videos.append(
                    {
                        "file_index": idx,
                        "rel_path": rel_path,
                        "name": name,
                        "stem": Path(name).stem.lower(),
                        "size": size,
                    }
                )
            elif ext in SUBTITLE_EXTENSIONS and size < 15 * 1024 * 1024:
                raw_subs.append(
                    {
                        "file_index": idx,
                        "rel_path": rel_path,
                        "name": name,
                        "stem": Path(name).stem.lower(),
                        "ext": ext,
                        "size": size,
                    }
                )
            elif ext in AUDIO_EXTENSIONS and size > 0:
                parent_name = Path(rel_path).parent.name
                label = f"{parent_name} — {Path(name).stem}" if parent_name and parent_name != "." else Path(name).stem
                raw_audio.append(
                    {
                        "file_index": idx,
                        "rel_path": rel_path,
                        "name": name,
                        "stem": Path(name).stem.lower(),
                        "ext": ext,
                        "size": size,
                        "label": label,
                    }
                )

        # Фильтруем явные sample/trailer-файлы, если в раздаче есть полноценные серии (>= 100 МБ)
        max_video_size = max((v["size"] for v in raw_videos), default=0)
        if max_video_size >= 100 * 1024 * 1024:
            junk_re = re.compile(r"\b(sample|trailer|ncop|nced)\b", re.IGNORECASE)
            filtered = [
                v for v in raw_videos
                if not (
                    junk_re.search(v["name"])
                    and v["size"] < 150 * 1024 * 1024
                    and v["size"] < max_video_size * 0.15
                )
            ]
            if filtered:
                raw_videos = filtered

        # Натуральная сортировка серий: Серия 2 идёт строго перед Серией 10
        raw_videos.sort(key=lambda item: _natural_key(item["rel_path"]))

        for ep_idx, video in enumerate(raw_videos):
            video["index"] = ep_idx
            video["subtitles"] = self._match_subtitles_for_video(video, raw_subs, len(raw_videos))
            video["audio_files"] = match_external_audio_for_video(video["stem"], raw_audio, len(raw_videos))

        self._episodes = raw_videos
        self._subtitle_files = raw_subs
        self._audio_files = raw_audio
        self._register_torrent_root()
        self._metadata_ready_event.set()

        if self._episodes and (
            self._auto_select_on_metadata
            or len(self._episodes) == 1
            or preferred_file_index is not None
        ):
            # Автоматический выбор первой серии (или восстановленной, если явно передана)
            target_ep = 0
            if preferred_file_index is not None:
                for ep in self._episodes:
                    if ep["file_index"] == preferred_file_index:
                        target_ep = ep["index"]
                        break
            self.select_episode(target_ep)

    def _match_subtitles_for_video(
        self,
        video: dict[str, Any],
        subs: list[dict[str, Any]],
        total_videos: int,
    ) -> list[dict[str, Any]]:
        return match_subtitles_for_video(video["stem"], subs, total_videos)

    def select_episode(self, episode_index: int) -> dict[str, Any]:
        if not self._handle or not self._torrent_info or not self._episodes:
            raise RuntimeError("Раздача ещё не готова или не содержит видеофайлов")

        if episode_index < 0 or episode_index >= len(self._episodes):
            raise IndexError(f"Некорректный индекс серии: {episode_index}")

        episode = self._episodes[episode_index]
        file_index = int(episode["file_index"])
        file_size = int(episode["size"])
        fs = self._torrent_info.files()

        # Включаем нативный последовательный режим, чтобы libtorrent не использовал rarest-first
        self._handle.set_flags(lt.torrent_flags.sequential_download)

        # Держим file_priority >= 1 для активной серии и всех файлов, где уже есть скачанные байты:
        # иначе libtorrent 2.x перекладывает пограничные куски в .parts partfile и может остановить торрент ошибкой.
        # Жёсткий последовательный горизонт задаём ниже через prioritize_pieces (не сбрасывая file_priority).
        try:
            file_prog = list(self._handle.file_progress())
        except Exception:
            file_prog = []

        prios = [0] * fs.num_files()
        for i in range(len(prios)):
            if i == file_index:
                prios[i] = 1
            elif i < len(file_prog) and file_prog[i] > 0:
                prios[i] = 1
        for sub in episode.get("subtitles", []):
            sub_idx = int(sub["file_index"])
            if 0 <= sub_idx < len(prios):
                prios[sub_idx] = 7

        self._handle.prioritize_files(prios)

        # Обнуляем приоритеты всех кусков (кроме субтитров активной серии), сохраняя file_priority >= 1
        num_pieces = int(self._torrent_info.num_pieces())
        piece_prios = [0] * num_pieces
        for sub in episode.get("subtitles", []):
            sub_idx = int(sub["file_index"])
            sub_size = int(sub["size"])
            if sub_size > 0:
                sub_first = int(self._torrent_info.map_file(sub_idx, 0, 1).piece)
                sub_last = int(self._torrent_info.map_file(sub_idx, max(0, sub_size - 1), 1).piece)
                for p in range(max(0, sub_first), min(num_pieces, sub_last + 1)):
                    piece_prios[p] = 7
        self._handle.prioritize_pieces(piece_prios)

        try:
            st_cur = self._handle.status()
            if st_cur.errc.value() != 0 or (st_cur.flags & lt.torrent_flags.paused):
                self._error_message = None
                self._handle.clear_error()
                self._handle.resume()
        except Exception:
            pass

        self._active_episode_index = episode_index
        self._active_file_index = file_index
        self._stream_generation += 1
        self._pending_seek_time = None

        first_req = self._torrent_info.map_file(file_index, 0, 1)
        last_req = self._torrent_info.map_file(file_index, max(0, file_size - 1), 1)
        self._active_first_piece = int(first_req.piece)
        self._active_last_piece = int(last_req.piece)
        self._cursor_piece = self._active_first_piece

        self._open_pieces.clear()
        self._deadline_pieces.clear()
        self._pinned_pieces.clear()
        self._handle.clear_piece_deadlines()

        # Служебные границы заголовка (до ~4 МБ) и хвоста (до ~2 МБ, индекс Cues/moov)
        piece_len = max(1, int(self._torrent_info.piece_length()))
        head_count = max(1, min(8, (4 * 1024 * 1024 + piece_len - 1) // piece_len))
        self._head_end_piece = min(self._active_last_piece, self._active_first_piece + head_count - 1)
        tail_count = max(1, min(2, (2 * 1024 * 1024 + piece_len - 1) // piece_len))
        self._tail_start_piece = max(self._active_first_piece, self._active_last_piece - tail_count + 1)

        # Запускаем жёсткий последовательный горизонт с самого начала файла
        self._apply_sliding_window(self._active_first_piece, force_clear=True)

        return episode

    def select_episode_by_file_index(self, file_index: int) -> dict[str, Any]:
        for ep in self._episodes:
            if ep["file_index"] == file_index:
                return self.select_episode(ep["index"])
        raise IndexError(f"Файл {file_index} не найден в списке серий")

    def update_playback_cursor(self, file_index: int, byte_offset: int) -> None:
        if not self._handle or not self._torrent_info or file_index != self._active_file_index:
            return
        episode = self.get_active_episode()
        if not episode:
            return
        safe_offset = max(0, min(int(byte_offset), max(0, int(episode["size"]) - 1)))
        cursor_piece = int(self._torrent_info.map_file(file_index, safe_offset, 1).piece)
        jump = abs(cursor_piece - self._cursor_piece)
        now = time.monotonic()

        if jump > 6:
            # Умная перемотка: отменяем старые дедлайны и перенаправляем загрузку в новую точку
            self._cursor_piece = cursor_piece
            self._apply_sliding_window(cursor_piece, force_clear=True)
            self._last_window_update = now
        elif cursor_piece > self._cursor_piece or (now - self._last_window_update) > 0.8:
            self._cursor_piece = cursor_piece
            self._apply_sliding_window(cursor_piece, force_clear=False)
            self._last_window_update = now

    def seek_to_ratio(self, file_index: int, ratio: float) -> None:
        if not self._handle or not self._torrent_info or file_index != self._active_file_index:
            return
        episode = self.get_active_episode()
        if not episode:
            return
        clamped = max(0.0, min(0.995, float(ratio)))
        byte_offset = int(clamped * max(0, int(episode["size"]) - 1))
        cursor_piece = int(self._torrent_info.map_file(file_index, byte_offset, 1).piece)
        self._stream_generation += 1
        self._cursor_piece = max(self._active_first_piece, min(cursor_piece, self._active_last_piece))
        self._apply_sliding_window(self._cursor_piece, force_clear=True)
        self._last_window_update = time.monotonic()

    async def _read_range(self, file_index: int, start: int, length: int) -> bytes:
        buf = bytearray()
        async for chunk in self.iter_file_bytes(file_index, start, start + length - 1, is_probe=True):
            buf.extend(chunk)
        return bytes(buf[:length])

    async def ensure_time_index(self, file_index: int) -> bool:
        """Строит индекс время->байт по Cues MKV/WebM или moov/sidx MP4/M4V/MOV."""
        if file_index in self._time_index:
            return True
        if file_index in self._time_index_busy:
            return False
        info = self.get_file_info(file_index)
        if not info:
            return False
        ext = Path(info["name"]).suffix.lower()
        if ext not in (".mkv", ".webm", ".mp4", ".m4v", ".mov"):
            return False
        self._time_index_busy.add(file_index)
        active_hash = self._info_hash
        try:
            size = int(info["size"])
            if ext in (".mp4", ".m4v", ".mov"):
                idx_pair = await parse_mp4_time_index(
                    lambda start, length: self._read_range(file_index, start, length),
                    size,
                )
                if not idx_pair or self._info_hash != active_hash:
                    return False
                self._time_index[file_index] = idx_pair
                logger.info("Индекс MP4 время->байт построен: %d точек (file=%d)", len(idx_pair[0]), file_index)
            else:
                head = await self._read_range(file_index, 0, min(size, 256 * 1024))
                seg = parse_segment_head(head)
                if not seg:
                    return False
                seg_start = int(seg["segment_start"])
                timescale = int(seg["timescale"])
                cues_rel = seg["cues_rel"]
                info_rel = seg["info_rel"]
                has_info = bool(seg["has_info"])

                # Цепочка вторичных SeekHead (например, SeekHead -> SeekHead -> Cues)
                if cues_rel is None and seg.get("seekhead_rels"):
                    queue = list(seg["seekhead_rels"])
                    visited: set[int] = set()
                    reads_done = 0
                    while queue and cues_rel is None and reads_done < 4:
                        sh_rel = int(queue.pop(0))
                        if sh_rel in visited:
                            continue
                        visited.add(sh_rel)
                        sh_abs = seg_start + sh_rel
                        if sh_abs >= size:
                            continue
                        reads_done += 1
                        sh_hdr = await self._read_range(file_index, sh_abs, min(16, size - sh_abs))
                        sh_hs = element_header_size(sh_hdr)
                        if not sh_hs:
                            continue
                        sh_total = min(sh_hs[0] + sh_hs[1], 256 * 1024, size - sh_abs)
                        sh_data = await self._read_range(file_index, sh_abs, sh_total)
                        for seek_id, seek_pos in parse_seekhead_entries(sh_data):
                            if seek_id == ID_CUES and cues_rel is None:
                                cues_rel = seek_pos
                            elif seek_id == ID_INFO and info_rel is None:
                                info_rel = seek_pos
                            elif seek_id == ID_SEEKHEAD and seek_pos not in visited and seek_pos not in queue:
                                queue.append(seek_pos)

                if not has_info and info_rel is not None:
                    info_abs = seg_start + int(info_rel)
                    if info_abs < size:
                        info_hdr = await self._read_range(file_index, info_abs, min(16, size - info_abs))
                        info_hs = element_header_size(info_hdr)
                        if info_hs:
                            info_total = min(info_hs[0] + info_hs[1], 64 * 1024, size - info_abs)
                            info_data = await self._read_range(file_index, info_abs, info_total)
                            parsed_ts = parse_info_timescale(info_data)
                            if parsed_ts:
                                timescale = parsed_ts

                if cues_rel is not None:
                    cues_abs: int | None = seg_start + int(cues_rel)
                else:
                    # Фолбэк: поиск Cues в последних 2 МБ файла (когда первые 256 КБ заняты шрифтами)
                    tail_len = min(size, 2 * 1024 * 1024)
                    tail_start = size - tail_len
                    tail_data = await self._read_range(file_index, tail_start, tail_len)
                    cues_abs = find_cues_in_tail(tail_data, tail_start, seg_start)

                if cues_abs is None or cues_abs >= size:
                    return False
                hdr = await self._read_range(file_index, cues_abs, min(16, size - cues_abs))
                hs = element_header_size(hdr)
                if not hs:
                    return False
                total = min(hs[0] + hs[1], 16 * 1024 * 1024, size - cues_abs)
                cues_data = await self._read_range(file_index, cues_abs, total)
                points = parse_cues(cues_data, seg_start, timescale)
                if len(points) < 2 or self._info_hash != active_hash:
                    return False
                self._time_index[file_index] = ([p[0] for p in points], [p[1] for p in points])
                logger.info("Индекс время->байт построен: %d точек (file=%d)", len(points), file_index)

            if self._pending_seek_time is not None and self._pending_seek_time[0] == file_index:
                pending_t = self._pending_seek_time[1]
                self._pending_seek_time = None
                self.seek_to_time(file_index, pending_t)
            return True
        except Exception as exc:
            logger.info("Не удалось построить индекс времени: %s", exc)
            return False
        finally:
            self._time_index_busy.discard(file_index)

    def has_time_index(self, file_index: int) -> bool:
        return file_index in self._time_index

    def byte_for_time(self, file_index: int, t: float) -> int | None:
        idx = self._time_index.get(file_index)
        if not idx:
            return None
        times, offsets = idx
        i = max(0, bisect.bisect_right(times, float(t)) - 1)
        return offsets[i]

    def time_for_byte(self, file_index: int, byte_offset: float) -> float | None:
        idx = self._time_index.get(file_index)
        if not idx:
            return None
        times, offsets = idx
        i = bisect.bisect_right(offsets, byte_offset) - 1
        if i < 0:
            return 0.0
        if i >= len(offsets) - 1:
            return times[-1]
        span = offsets[i + 1] - offsets[i]
        if span <= 0:
            return times[i]
        frac = (byte_offset - offsets[i]) / span
        return times[i] + frac * (times[i + 1] - times[i])

    def set_pending_seek_time(self, file_index: int, t: float) -> None:
        self._pending_seek_time = (int(file_index), max(0.0, float(t)))

    def seek_to_time(self, file_index: int, t: float) -> bool:
        """Направляет загрузку на реальный байт, соответствующий времени (по Cues/moov)."""
        if not self._handle or not self._torrent_info or file_index != self._active_file_index:
            return False
        off = self.byte_for_time(file_index, t)
        if off is None:
            self._pending_seek_time = (int(file_index), max(0.0, float(t)))
            return False
        self._pending_seek_time = None
        self._stream_generation += 1
        piece = int(self._torrent_info.map_file(file_index, int(off), 1).piece)
        self._cursor_piece = max(self._active_first_piece, min(piece, self._active_last_piece))
        self._apply_sliding_window(self._cursor_piece, force_clear=True)
        self._last_window_update = time.monotonic()
        return True

    def ranges_to_time(self, file_index: int, ranges: list[list[float]], duration: float) -> list[list[float]]:
        """Переводит скачанные диапазоны (доли файла по байтам) в доли длительности по времени."""
        if duration <= 0 or file_index not in self._time_index:
            return ranges
        info = self.get_file_info(file_index)
        if not info:
            return ranges
        size = float(info["size"])
        out: list[list[float]] = []
        for a, b in ranges:
            ta = self.time_for_byte(file_index, a * size)
            tb = self.time_for_byte(file_index, b * size) if b < 0.9999 else duration
            if ta is None or tb is None:
                return ranges
            out.append([round(max(0.0, min(1.0, ta / duration)), 4), round(max(0.0, min(1.0, tb / duration)), 4)])
        return out

    def _pin_pieces(self, pieces: list[int]) -> None:
        for p in pieces:
            self._pinned_pieces[p] = self._pinned_pieces.get(p, 0) + 1

    def _unpin_pieces(self, pieces: list[int]) -> None:
        for p in pieces:
            rem = self._pinned_pieces.get(p, 0) - 1
            if rem <= 0:
                self._pinned_pieces.pop(p, None)
            else:
                self._pinned_pieces[p] = rem

    def _apply_sliding_window(self, start_piece: int, force_clear: bool = False) -> None:
        if not self._handle or not self._torrent_info or self._active_file_index is None:
            return
        start_p = max(self._active_first_piece, min(start_piece, self._active_last_piece))
        piece_len = max(1, int(self._torrent_info.piece_length()))
        # Открываем только узкий фронт (~64 МБ, 3..32 кусков подряд)
        horizon_count = max(6, min(48, (128 * 1024 * 1024 + piece_len - 1) // piece_len))

        if force_clear:
            self._handle.clear_piece_deadlines()
            self._deadline_pieces.clear()

        desired: dict[int, int] = {}
        deadlines: dict[int, int] = {}

        # Заголовок файла (первый кусок — абсолютный приоритет 0 мс для мгновенного старта)
        for offset, p in enumerate(range(self._active_first_piece, self._head_end_piece + 1)):
            if not self._handle.have_piece(p):
                desired[p] = 7
                deadlines[p] = 0 if offset == 0 else 40 + offset * 40

        # Хвост файла (индекс Cues в MKV / moov в MP4 — после куска №0)
        for p in range(self._tail_start_piece, self._active_last_piece + 1):
            if not self._handle.have_piece(p):
                desired[p] = 7
                deadlines[p] = 250

        # Строго последовательный фронт от курсора вперёд
        idx = 0
        for p in range(start_p, self._active_last_piece + 1):
            if self._handle.have_piece(p):
                continue
            if idx == 0:
                desired[p] = 7
                deadlines[p] = 0
            elif idx == 1:
                desired[p] = 7
                deadlines[p] = 150
            else:
                desired[p] = max(desired.get(p, 0), 6)
            idx += 1
            if idx >= horizon_count:
                break

        # Если до конца файла всё уже скачано — докачиваем любые пропущенные куски (backfill) с дедлайнами
        backfill = 0
        if idx == 0:
            for p in range(self._active_first_piece, self._active_last_piece + 1):
                if self._handle.have_piece(p):
                    continue
                if backfill == 0:
                    desired[p] = 7
                    deadlines[p] = 350
                elif backfill == 1:
                    desired[p] = 7
                    deadlines[p] = 600
                else:
                    desired[p] = max(desired.get(p, 0), 6)
                backfill += 1
                if backfill >= horizon_count:
                    break

        # Предзагрузка следующей серии (Next-Episode Prefetch), когда текущая докачалась на 100%
        self._prefetch_active_episode_index = None
        if idx == 0 and backfill == 0 and self._active_episode_index is not None:
            next_idx = self._active_episode_index + 1
            if 0 <= next_idx < len(self._episodes):
                next_ep = self._episodes[next_idx]
                next_fi = int(next_ep["file_index"])
                next_size = int(next_ep["size"])
                if next_size > 0:
                    next_first = int(self._torrent_info.map_file(next_fi, 0, 1).piece)
                    next_last = int(self._torrent_info.map_file(next_fi, max(0, next_size - 1), 1).piece)
                    if self._handle.file_priority(next_fi) == 0:
                        self._handle.file_priority(next_fi, 1)
                        # file_priority(1) включает все куски файла — сразу обнуляем их,
                        # ниже desired откроет только префетч-окно и хвост.
                        for p in range(next_first, next_last + 1):
                            if not self._handle.have_piece(p):
                                self._handle.piece_priority(p, 0)
                    prefetch_limit = max(2, min(16, (32 * 1024 * 1024 + piece_len - 1) // piece_len))
                    prefetched_any = False
                    pf_count = 0
                    for p in range(next_first, next_last + 1):
                        if self._handle.have_piece(p):
                            continue
                        desired[p] = max(desired.get(p, 0), 5)
                        prefetched_any = True
                        pf_count += 1
                        if pf_count >= prefetch_limit:
                            break
                    if not self._handle.have_piece(next_last):
                        desired[next_last] = max(desired.get(next_last, 0), 5)
                        prefetched_any = True
                    # Внешние субтитры следующей серии
                    for sub in next_ep.get("subtitles", []):
                        sub_fi = int(sub["file_index"])
                        if self._handle.file_priority(sub_fi) == 0:
                            self._handle.file_priority(sub_fi, 5)
                    if prefetched_any:
                        self._prefetch_active_episode_index = next_idx

        # Фоновое полное скачивание выбранных пользователем файлов («скачать сезон на потом»)
        if self._full_download_files:
            fs_full = self._torrent_info.files()
            num_files_full = int(fs_full.num_files())
            for full_fi in list(self._full_download_files):
                if not (0 <= full_fi < num_files_full):
                    continue
                f_size_full = int(fs_full.file_size(full_fi))
                if f_size_full <= 0:
                    continue
                if self._handle.file_priority(full_fi) == 0:
                    self._handle.file_priority(full_fi, 1)
                fp_full = int(self._torrent_info.map_file(full_fi, 0, 1).piece)
                lp_full = int(self._torrent_info.map_file(full_fi, f_size_full - 1, 1).piece)
                for p in range(fp_full, lp_full + 1):
                    if not self._handle.have_piece(p):
                        desired.setdefault(p, 1)

        # Защищаем активные probe-, индекс- и субтитровые куски от сброса в _maintenance_loop
        num_pieces_total = int(self._torrent_info.num_pieces())
        for p, cnt in list(self._pinned_pieces.items()):
            if cnt <= 0 or not (0 <= p < num_pieces_total) or self._handle.have_piece(p):
                self._pinned_pieces.pop(p, None)
                continue
            desired[p] = 7
            deadlines[p] = 0

        # Применяем дифф: всё за пределами фронта сбрасываем строго в 0 (dont_download)
        for p in list(self._open_pieces.keys()):
            if self._handle.have_piece(p):
                self._open_pieces.pop(p, None)
                self._deadline_pieces.discard(p)
            elif p not in desired:
                self._handle.piece_priority(p, 0)
                self._handle.reset_piece_deadline(p)
                self._open_pieces.pop(p, None)
                self._deadline_pieces.discard(p)

        for p, prio in desired.items():
            if self._open_pieces.get(p) != prio:
                self._handle.piece_priority(p, prio)
                self._open_pieces[p] = prio

        for p, dl_ms in deadlines.items():
            if p not in self._deadline_pieces:
                self._handle.set_piece_deadline(p, dl_ms)
                self._deadline_pieces.add(p)

        self._sync_upload_limit(bool(desired))

    def get_active_episode(self) -> dict[str, Any] | None:
        if self._active_episode_index is None or not (0 <= self._active_episode_index < len(self._episodes)):
            return None
        return self._episodes[self._active_episode_index]

    def get_file_info(self, file_index: int) -> dict[str, Any] | None:
        if not self._torrent_info:
            return None
        fs = self._torrent_info.files()
        if not (0 <= file_index < fs.num_files()):
            return None
        rel_path = fs.file_path(file_index).replace("\\", "/")
        return {
            "file_index": file_index,
            "rel_path": rel_path,
            "name": Path(rel_path).name,
            "size": int(fs.file_size(file_index)),
            "full_path": self._save_path / rel_path,
        }

    def get_info_hash(self) -> str | None:
        return self._info_hash

    def get_torrent_name(self) -> str:
        if self._torrent_info:
            return str(self._torrent_info.name())
        if self._handle and self._handle.is_valid():
            return str(self._handle.status().name or "")
        return ""

    def get_source_label(self) -> str:
        return self._source_label

    async def read_piece_bytes(self, piece_idx: int, file_index: int | None = None, file_offset: int = 0) -> bytes:
        if not self._handle or not self._info_hash or not self._torrent_info:
            raise RuntimeError("Нет активной раздачи")

        cached = self._cache_get(self._info_hash, piece_idx)
        if cached is not None:
            return cached

        loop = asyncio.get_running_loop()
        key = (self._info_hash, piece_idx)
        fut: asyncio.Future[bytes] = loop.create_future()
        waiters = self._pending_reads.setdefault(key, [])
        is_first = len(waiters) == 0
        waiters.append(fut)

        if is_first:
            try:
                self._handle.read_piece(piece_idx)
            except Exception as exc:
                failed = self._pending_reads.pop(key, [])
                err = RuntimeError(f"Ошибка вызова read_piece({piece_idx}): {exc}")
                for w in failed:
                    if w is not fut and not w.done():
                        w.set_exception(err)
                raise err from exc

        try:
            return await asyncio.wait_for(fut, timeout=4.0)
        except asyncio.TimeoutError:
            # Убираем зависший Future и пробуем резервное чтение файла с диска (если кусок уже скачан)
            waiters = self._pending_reads.get(key, [])
            if fut in waiters:
                waiters.remove(fut)
            if not waiters:
                self._pending_reads.pop(key, None)
            if file_index is not None and self._handle.have_piece(piece_idx):
                data = await self._fallback_disk_piece_read(piece_idx)
                if data is not None:
                    self._cache_put(self._info_hash, piece_idx, data)
                    return data
            raise RuntimeError(f"Таймаут чтения куска {piece_idx}")

    async def _fallback_disk_piece_read(self, piece_idx: int) -> bytes | None:
        if not self._torrent_info:
            return None
        ti = self._torrent_info
        piece_len = int(ti.piece_size(piece_idx))
        fs = ti.files()
        slices = ti.map_block(piece_idx, 0, piece_len)
        save_path = self._save_path

        def _read_sync() -> bytes:
            out = bytearray()
            for sl in slices:
                rel_path = fs.file_path(sl.file_index)
                fpath = save_path / rel_path
                with open(fpath, "rb") as fh:
                    fh.seek(sl.offset)
                    chunk = fh.read(sl.size)
                    out.extend(chunk)
            return bytes(out)

        try:
            return await asyncio.to_thread(_read_sync)
        except OSError:
            return None

    async def iter_file_bytes(
        self,
        file_index: int,
        start_offset: int,
        end_offset: int,
        is_probe: bool = False,
    ) -> AsyncIterator[bytes]:
        if not self._handle or not self._torrent_info or not self._info_hash:
            raise RuntimeError("Нет активной раздачи")

        active_hash = self._info_hash
        ti = self._torrent_info
        file_info = self.get_file_info(file_index)
        if not file_info:
            raise FileNotFoundError(f"Файл {file_index} не найден в раздаче")

        file_size = int(file_info["size"])
        if file_size == 0 or start_offset >= file_size:
            return

        end_offset = min(int(end_offset), file_size - 1)
        pos = max(0, int(start_offset))
        piece_len = int(ti.piece_length())
        head_read_threshold = max(4 * 1024 * 1024, piece_len * 2)
        tail_read_threshold = max(0, file_size - max(4 * 1024 * 1024, piece_len * 2))
        is_head_index_read = pos < head_read_threshold and self._cursor_piece > self._head_end_piece + 2
        is_tail_index_read = pos >= tail_read_threshold and self._cursor_piece < self._tail_start_piece - 2

        is_main_stream = (not is_probe) and (not is_head_index_read) and (not is_tail_index_read)
        end_req_piece = int(ti.map_file(file_index, end_offset, 1).piece)
        max_ahead_piece = self._active_last_piece if is_main_stream else end_req_piece
        my_gen = self._stream_generation
        if is_main_stream:
            self.update_playback_cursor(file_index, pos)
            my_gen = self._stream_generation
        t_start = time.monotonic()
        first_chunk_logged = is_probe

        while pos <= end_offset:
            if not self._running or not self._handle or self._info_hash != active_hash:
                return
            if is_main_stream and self._stream_generation != my_gen:
                return

            req_len = min(end_offset - pos + 1, piece_len)
            req = ti.map_file(file_index, pos, req_len)
            piece_idx = int(req.piece)

            piece_data = self._cache_get(active_hash, piece_idx)
            if piece_data is None:
                if not self._handle.have_piece(piece_idx):
                    if is_main_stream and self._stream_generation != my_gen:
                        return
                    # Мгновенный приоритет запрошенному куску и нескольким следующим
                    burst_pieces = [piece_idx]
                    self._handle.piece_priority(piece_idx, 7)
                    self._open_pieces[piece_idx] = 7
                    self._handle.set_piece_deadline(piece_idx, 0)
                    self._deadline_pieces.add(piece_idx)
                    for step in range(1, 4):
                        next_p = piece_idx + step
                        if next_p <= max_ahead_piece and not self._handle.have_piece(next_p):
                            burst_pieces.append(next_p)
                            self._handle.piece_priority(next_p, 7)
                            self._open_pieces[next_p] = 7
                            self._handle.set_piece_deadline(next_p, step * 60)
                            self._deadline_pieces.add(next_p)

                    # Ждём загрузки нужного куска (закрепляя probe/индекс/субтитровые куски от сброса)
                    if not is_main_stream:
                        self._pin_pieces(burst_pieces)
                    try:
                        wait_start = time.monotonic()
                        while not self._handle.have_piece(piece_idx):
                            if not self._running or not self._handle or self._info_hash != active_hash:
                                return
                            if is_main_stream and self._stream_generation != my_gen:
                                return
                            if time.monotonic() - wait_start > 180:
                                raise RuntimeError(f"Превышено время ожидания куска {piece_idx}")
                            await asyncio.sleep(0.08)
                    finally:
                        if not is_main_stream:
                            self._unpin_pieces(burst_pieces)

                piece_data = await self.read_piece_bytes(piece_idx, file_index=file_index, file_offset=pos)

            slice_start = int(req.start)
            slice_end = slice_start + int(req.length)
            chunk = piece_data[slice_start:slice_end]
            if not chunk:
                break

            if not first_chunk_logged:
                first_chunk_logged = True
                logger.info(
                    "Диагностика: старт чтения offset=%d (кусок %d, курсор %d) -> первые данные через %.2f с",
                    start_offset, piece_idx, self._cursor_piece, time.monotonic() - t_start,
                )

            # Отдаём дробными блоками по 512 КБ для быстрого отклика HTTP/mpv
            sub_pos = 0
            chunk_len = len(chunk)
            while sub_pos < chunk_len:
                if is_main_stream and self._stream_generation != my_gen:
                    return
                sub_end = min(chunk_len, sub_pos + STREAM_CHUNK_SIZE)
                yield chunk[sub_pos:sub_end]
                sub_pos = sub_end

            pos += chunk_len

            if is_main_stream and self._stream_generation == my_gen and file_index == self._active_file_index:
                self.update_playback_cursor(file_index, pos)

    async def read_entire_file_bytes(self, file_index: int, max_bytes: int = 15 * 1024 * 1024) -> bytes:
        info = self.get_file_info(file_index)
        if not info:
            raise FileNotFoundError(f"Файл {file_index} не найден")
        size = int(info["size"])
        if size > max_bytes:
            raise ValueError("Файл субтитров слишком большой")
        # Приоритет для файла субтитров, если он ещё не скачан
        if self._handle and self._torrent_info:
            if self._handle.file_priority(file_index) == 0:
                self._handle.file_priority(file_index, 7)
        buf = bytearray()
        async for chunk in self.iter_file_bytes(file_index, 0, size - 1, is_probe=True):
            buf.extend(chunk)
        return bytes(buf)

    async def materialize_subtitle_utf8(self, sub_file_index: int, out_dir: Path) -> Path:
        """Скачивает внешний файл субтитров из торрента и сохраняет его в UTF-8 для mpv."""
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        info = self.get_file_info(sub_file_index)
        if not info:
            raise FileNotFoundError(f"Файл субтитров {sub_file_index} не найден")
        raw = await self.read_entire_file_bytes(sub_file_index)
        text = decode_subtitle_bytes(raw)
        safe_name = f"{self._info_hash or 'sub'}_{sub_file_index}_{info['name']}"
        out_path = out_dir / safe_name
        out_path.write_text(text, encoding="utf-8")
        return out_path

    def _compute_downloaded_ranges(self, pieces: Any = None) -> list[list[float]]:
        if not self._handle or not self._torrent_info or self._active_file_index is None:
            return []
        first_p = self._active_first_piece
        last_p = self._active_last_piece
        total_p = max(1, last_p - first_p + 1)

        use_bitfield = False
        if pieces is not None:
            try:
                use_bitfield = len(pieces) > last_p
            except TypeError:
                use_bitfield = False

        ranges: list[list[float]] = []
        run_start: int | None = None

        for idx in range(total_p):
            have = bool(pieces[first_p + idx]) if use_bitfield else bool(self._handle.have_piece(first_p + idx))
            if have and run_start is None:
                run_start = idx
            elif not have and run_start is not None:
                ranges.append([round(run_start / total_p, 4), round(idx / total_p, 4)])
                run_start = None

        if run_start is not None:
            ranges.append([round(run_start / total_p, 4), 1.0])

        # Ограничиваем количество интервалов для лёгкого рендера таймлайна
        if len(ranges) > 150:
            merged: list[list[float]] = []
            step = len(ranges) / 150.0
            i = 0.0
            while int(i) < len(ranges):
                chunk = ranges[int(i) : max(int(i) + 1, int(i + step))]
                merged.append([chunk[0][0], chunk[-1][1]])
                i += step
            ranges = merged

        return ranges

    def get_status(self) -> dict[str, Any]:
        if not self._handle or not self._handle.is_valid():
            return {
                "state": "error" if self._error_message else "idle",
                "error": self._error_message,
                "info_hash": None,
                "name": "",
                "download_rate": 0,
                "upload_rate": 0,
                "num_peers": 0,
                "num_seeds": 0,
                "has_metadata": False,
                "sequential": False,
                "episodes": [],
                "active_episode_index": None,
                "active_file_index": None,
                "file_progress": 0.0,
                "downloaded_ranges": [],
            }

        if hasattr(lt, "status_flags_t") and hasattr(lt.status_flags_t, "query_pieces"):
            status = self._handle.status(lt.status_flags_t.query_pieces)
        else:
            status = self._handle.status()
        has_meta = bool(status.has_metadata and self._torrent_info is not None)

        state = "metadata"
        if self._error_message:
            state = "error"
        elif has_meta:
            if status.is_seeding:
                state = "seeding"
            else:
                state = "downloading"

        file_progress_list: list[int] = []
        if has_meta:
            try:
                file_progress_list = list(self._handle.file_progress())
            except Exception:
                file_progress_list = []

        episodes_out: list[dict[str, Any]] = []
        active_file_progress = 0.0
        for ep in self._episodes:
            f_idx = int(ep["file_index"])
            size = int(ep["size"])
            done = int(file_progress_list[f_idx]) if f_idx < len(file_progress_list) else 0
            prog = (done / size) if size > 0 else 0.0
            if f_idx == self._active_file_index:
                active_file_progress = prog
            episodes_out.append(
                {
                    "index": ep["index"],
                    "file_index": f_idx,
                    "name": ep["name"],
                    "rel_path": ep["rel_path"],
                    "size": size,
                    "downloaded_bytes": done,
                    "progress": round(min(1.0, max(0.0, prog)), 4),
                    "is_active": f_idx == self._active_file_index,
                    "is_prefetching": ep["index"] == self._prefetch_active_episode_index,
                    "is_full_download": f_idx in self._full_download_files,
                    "audio_files": list(ep.get("audio_files") or []),
                }
            )

        return {
            "state": state,
            "error": self._error_message,
            "info_hash": self._info_hash,
            "name": self.get_torrent_name(),
            "download_rate": int(status.download_rate),
            "upload_rate": int(status.upload_rate),
            "num_peers": int(status.num_peers),
            "num_seeds": int(status.num_seeds),
            "has_metadata": has_meta,
            "sequential": bool(status.flags & lt.torrent_flags.sequential_download),
            "episodes": episodes_out,
            "active_episode_index": self._active_episode_index,
            "active_file_index": self._active_file_index,
            "file_progress": round(min(1.0, max(0.0, active_file_progress)), 4),
            "downloaded_ranges": self._compute_downloaded_ranges(getattr(status, "pieces", None)) if has_meta else [],
        }
