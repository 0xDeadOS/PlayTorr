"""Локальный HTTP-сервер последовательного стриминга торрентов для десктопного приложения."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import shutil
import socket
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Coroutine
from urllib.parse import quote

from aiohttp import web

from backend.state_store import StateStore
from backend.torrent_manager import TorrentManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("playtorr")

if getattr(sys, "frozen", False):
    APP_BASE_DIR = Path(sys.executable).resolve().parent
else:
    APP_BASE_DIR = Path(__file__).resolve().parent

PROJECT_ROOT = APP_BASE_DIR

MEDIA_CONTENT_TYPES = {
    ".mkv": "video/x-matroska",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".webm": "video/webm",
    ".ts": "video/mp2t",
    ".m2ts": "video/mp2t",
    ".wmv": "video/x-ms-wmv",
    ".flv": "video/x-flv",
    ".mka": "audio/x-matroska",
    ".ac3": "audio/ac3",
    ".eac3": "audio/eac3",
    ".dts": "audio/vnd.dts",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
}


def _find_free_port(preferred: int = 8765) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return int(s.getsockname()[1])
        except OSError:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])


def _get_path_size(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        try:
            return int(path.stat().st_size)
        except OSError:
            return 0
    total = 0
    for root, _, files in os.walk(path):
        for fname in files:
            try:
                total += os.path.getsize(os.path.join(root, fname))
            except OSError:
                continue
    return total


def _is_strictly_inside(target: Path, parent: Path) -> bool:
    try:
        t_res = target.resolve()
        p_res = parent.resolve()
        return t_res != p_res and t_res.is_relative_to(p_res)
    except (OSError, ValueError):
        return False


_QUOTA_LOCK = threading.Lock()


def _extract_files_from_torrent_info(ti: Any, save_path: Path) -> list[Path]:
    """Извлекает список полных путей файлов раздачи из libtorrent torrent_info."""
    if ti is None:
        return []
    try:
        fs = ti.files()
        num = int(fs.num_files())
        out: list[Path] = []
        for i in range(num):
            rel = fs.file_path(i).replace("\\", "/")
            if rel and rel not in (".", ".."):
                out.append((save_path / rel).resolve())
        return out
    except Exception:
        return []


def _extract_files_from_torrent_or_resume(
    store: StateStore,
    resume_dir: Path | None,
    info_hash: str,
    save_path_hint: Path | None = None,
) -> tuple[list[Path], Path | None]:
    """Пытается восстановить список файлов раздачи из .fastresume или копии .torrent."""
    ih = (info_hash or "").strip().lower()
    if not ih or ih.startswith("local:"):
        return [], None
    import libtorrent as lt

    if resume_dir is not None and resume_dir.is_dir():
        resume_file = resume_dir / f"{ih}.fastresume"
        if resume_file.is_file():
            try:
                params = lt.read_resume_data(resume_file.read_bytes())
                sp = Path(str(params.save_path)).resolve() if params.save_path else save_path_hint
                if sp is not None and params.ti is not None:
                    files = _extract_files_from_torrent_info(params.ti, sp)
                    if files:
                        return files, sp
            except Exception:
                pass

    torrent_file = store.torrents_dir / f"{ih}.torrent"
    if torrent_file.is_file():
        try:
            decoded = lt.bdecode(torrent_file.read_bytes())
            if decoded:
                ti = lt.torrent_info(decoded)
                sp = save_path_hint or store.get_download_dir()
                files = _extract_files_from_torrent_info(ti, sp)
                if files:
                    return files, sp
        except Exception:
            pass
    return [], None


def _collect_fastresume_entries(resume_dir: Path | None) -> list[tuple[str, Path, Path, list[Path]]]:
    """Извлекает (info_hash, root_path, save_path, file_paths) из .fastresume файлов."""
    if resume_dir is None or not resume_dir.is_dir():
        return []
    import libtorrent as lt

    entries: list[tuple[str, Path, Path, list[Path]]] = []
    for p in resume_dir.glob("*.fastresume"):
        try:
            params = lt.read_resume_data(p.read_bytes())
            save_path = Path(str(params.save_path)).resolve() if params.save_path else None
            if not save_path or params.ti is None:
                continue
            files = _extract_files_from_torrent_info(params.ti, save_path)
            if not files:
                continue
            first_rel = params.ti.files().file_path(0).replace("\\", "/")
            top = first_rel.split("/", 1)[0]
            if not top or top in (".", ".."):
                continue
            root = (save_path / top).resolve()
            if _is_strictly_inside(root, save_path):
                entries.append((p.stem.lower(), root, save_path, files))
        except Exception:
            continue
    return entries


def _collect_parts_files(allowed_roots: list[Path]) -> list[Path]:
    parts: list[Path] = []
    seen: set[str] = set()
    for root in allowed_roots:
        if not root.is_dir():
            continue
        try:
            for entry in root.iterdir():
                if entry.is_file() and entry.name.lower().endswith(".parts"):
                    res = entry.resolve()
                    norm = os.path.normcase(str(res))
                    if norm not in seen:
                        seen.add(norm)
                        parts.append(res)
        except OSError:
            continue
    return parts


def _collect_managed_cache_targets(store: StateStore, resume_dir: Path | None = None) -> list[Path]:
    """Собирает только те файлы/папки, которые принадлежат самому PlayTorr."""
    allowed_roots = store.get_allowed_download_roots()
    candidates: list[Path] = []
    for info in store.get_all_managed_torrents().values():
        if info.get("files"):
            candidates.extend(Path(f) for f in info["files"])
        elif info.get("root"):
            candidates.append(Path(info["root"]))
    candidates.extend(store.get_managed_downloads())
    for _ih, root, _sp, files in _collect_fastresume_entries(resume_dir):
        candidates.extend(files if files else [root])
    candidates.extend(_collect_parts_files(allowed_roots))

    unique: list[Path] = []
    seen: set[str] = set()
    for cand in candidates:
        try:
            res = cand.resolve()
        except OSError:
            continue
        if not any(_is_strictly_inside(res, root) for root in allowed_roots):
            continue
        key = os.path.normcase(str(res))
        if key not in seen:
            seen.add(key)
            unique.append(res)
    return unique


def _sum_existing_files(files: list[Path], allowed_roots: list[Path]) -> int:
    total = 0
    seen: set[str] = set()
    for f in files:
        try:
            res = f.resolve()
        except OSError:
            continue
        if not any(_is_strictly_inside(res, root) for root in allowed_roots):
            continue
        key = os.path.normcase(str(res))
        if key in seen or not res.is_file():
            continue
        seen.add(key)
        try:
            total += int(res.stat().st_size)
        except OSError:
            continue
    return total


def get_managed_cache_size(store: StateStore, resume_dir: Path | None = None) -> int:
    """Возвращает суммарный размер только управляемых файлов раздач плеера (без чужих файлов)."""
    allowed_roots = store.get_allowed_download_roots()
    counted_files: list[Path] = []
    covered_roots: set[str] = set()

    for ih, info in store.get_all_managed_torrents().items():
        root_str = info.get("root") or ""
        save_str = info.get("save_path") or ""
        files = [Path(f) for f in (info.get("files") or [])]
        if not files:
            save_hint = Path(save_str) if save_str else (Path(root_str).parent if root_str else None)
            recovered, _sp = _extract_files_from_torrent_or_resume(store, resume_dir, ih, save_hint)
            files = recovered
        if files:
            counted_files.extend(files)
            if root_str:
                try:
                    covered_roots.add(os.path.normcase(str(Path(root_str).resolve())))
                except OSError:
                    pass
        elif root_str:
            p = Path(root_str)
            if p.is_file():
                counted_files.append(p)

    for _ih, root, _sp, files in _collect_fastresume_entries(resume_dir):
        counted_files.extend(files)
        try:
            covered_roots.add(os.path.normcase(str(root.resolve())))
        except OSError:
            pass

    counted_files.extend(_collect_parts_files(allowed_roots))

    # Для старых записей managed_downloads без записи в managed_torrents учитываем только файлы
    for target in store.get_managed_downloads():
        try:
            res = target.resolve()
        except OSError:
            continue
        norm = os.path.normcase(str(res))
        if norm in covered_roots:
            continue
        if res.is_file():
            counted_files.append(res)

    return _sum_existing_files(counted_files, allowed_roots)


def delete_managed_files(files: list[Path], root: Path | None, allowed_roots: list[Path]) -> int:
    """Безопасно удаляет только перечисленные файлы торрента и затем пустые папки."""
    freed = 0
    candidate_dirs: set[Path] = set()
    root_res: Path | None = None
    if root is not None:
        try:
            root_res = root.resolve()
        except OSError:
            root_res = None

    for f in files:
        try:
            res = f.resolve()
        except OSError:
            continue
        if not any(_is_strictly_inside(res, ar) for ar in allowed_roots):
            logger.warning("Пропущено небезопасное удаление файла вне папок загрузок: %s", res)
            continue
        if not res.exists() or not res.is_file():
            continue
        try:
            sz = int(res.stat().st_size)
            res.unlink(missing_ok=True)
            freed += sz
        except OSError:
            continue
        # Собираем родительские директории до корня раздачи для удаления только если они пусты
        parent = res.parent
        while any(_is_strictly_inside(parent, ar) for ar in allowed_roots):
            candidate_dirs.add(parent)
            if root_res is not None and os.path.normcase(str(parent)) == os.path.normcase(str(root_res)):
                break
            if parent.parent == parent:
                break
            parent = parent.parent

    if root_res is not None and root_res.is_dir() and any(_is_strictly_inside(root_res, ar) for ar in allowed_roots):
        candidate_dirs.add(root_res)

    # Удаляем директории снизу вверх, ТОЛЬКО если они пустые (чужие файлы пользователя не трогаем)
    for d in sorted(candidate_dirs, key=lambda p: len(p.parts), reverse=True):
        try:
            if d.is_dir():
                d.rmdir()
        except OSError:
            # Папка не пуста (есть чужие файлы) или занята — оставляем её
            continue

    return freed


def delete_managed_torrent(
    store: StateStore,
    info_hash: str,
    resume_dir: Path | None = None,
) -> int:
    """Безопасно удаляет файлы конкретной раздачи (без удаления чужих файлов в той же папке)."""
    ih = (info_hash or "").strip().lower()
    if not ih or ih.startswith("local:"):
        return 0
    allowed_roots = store.get_allowed_download_roots()
    mt = store.get_managed_torrent(ih)
    root_path: Path | None = Path(mt["root"]) if (mt and mt.get("root")) else None
    save_hint: Path | None = Path(mt["save_path"]) if (mt and mt.get("save_path")) else (root_path.parent if root_path else None)
    files: list[Path] = [Path(f) for f in (mt.get("files") or [])] if mt else []

    if not files:
        recovered, recovered_sp = _extract_files_from_torrent_or_resume(store, resume_dir, ih, save_hint)
        if recovered:
            files = recovered
            if save_hint is None:
                save_hint = recovered_sp

    freed = 0
    if files:
        freed = delete_managed_files(files, root_path, allowed_roots)
    elif root_path is not None:
        try:
            res = root_path.resolve()
            if any(_is_strictly_inside(res, ar) for ar in allowed_roots):
                if res.is_file():
                    freed = _get_path_size(res)
                    res.unlink(missing_ok=True)
                elif res.is_dir():
                    logger.warning(
                        "Список файлов раздачи %s неизвестен; пропуск rmtree для защиты пользовательских файлов: %s",
                        ih,
                        res,
                    )
                    try:
                        res.rmdir()
                    except OSError:
                        pass
        except OSError:
            pass

    store.remove_managed_torrent(ih)
    if resume_dir is not None:
        (resume_dir / f"{ih}.fastresume").unlink(missing_ok=True)
    return freed


def delete_managed_path(target: Path, allowed_roots: list[Path]) -> int:
    """Безопасно удаляет один управляемый файл (или пустую папку). Не удаляет непустые директории вслепую."""
    try:
        res = target.resolve()
    except OSError:
        return 0
    if not res.exists():
        return 0
    if not any(_is_strictly_inside(res, root) for root in allowed_roots):
        logger.warning("Пропущено небезопасное удаление вне папки загрузок: %s", res)
        return 0
    try:
        if res.is_file():
            freed = _get_path_size(res)
            res.unlink(missing_ok=True)
            return freed
        if res.is_dir():
            logger.warning(
                "Пропущено рекурсивное удаление каталога без списка файлов торрента: %s",
                res,
            )
            try:
                res.rmdir()
            except OSError:
                pass
            return 0
    except OSError:
        return 0
    return 0


def clear_managed_cache(store: StateStore, tm: TorrentManager) -> int:
    """Удаляет только кэш раздач плеера, не затрагивая посторонние файлы пользователя."""
    allowed_roots = store.get_allowed_download_roots()
    freed = 0

    # 1. Удаляем все зарегистрированные в managed_torrents раздачи строго по списку файлов
    for ih in list(store.get_all_managed_torrents().keys()):
        freed += delete_managed_torrent(store, ih, resume_dir=tm.resume_dir)

    # 2. Удаляем раздачи, известные только по .fastresume
    for ih, root, _sp, files in _collect_fastresume_entries(tm.resume_dir):
        freed += delete_managed_files(files, root, allowed_roots)

    # 3. Удаляем оставшиеся старые пути (файлы и пустые папки)
    for target in store.get_managed_downloads():
        freed += delete_managed_path(target, allowed_roots)

    # 4. Удаляем служебные .parts-файлы libtorrent
    for part_file in _collect_parts_files(allowed_roots):
        freed += delete_managed_path(part_file, allowed_roots)

    store.clear_managed_downloads()
    tm.clear_resume_data()
    return freed


def enforce_cache_quota(
    store: StateStore,
    resume_dir: Path | None = None,
    active_info_hash: str | None = None,
    quota_bytes_override: int | None = None,
) -> int:
    """LRU-автоочистка старых неактивных раздач при превышении дисковой квоты (история сохраняется)."""
    if not _QUOTA_LOCK.acquire(blocking=False):
        return 0
    try:
        if quota_bytes_override is not None:
            quota_bytes = int(quota_bytes_override)
        else:
            quota_gb = int(store.get_settings().get("cache_quota_gb", 0) or 0)
            quota_bytes = quota_gb * (1024 ** 3)
        if quota_bytes <= 0:
            return 0

        allowed_roots = store.get_allowed_download_roots()
        active_ih = (active_info_hash or "").strip().lower()

        hist_updated: dict[str, float] = {}
        for item in store.get_history():
            ih_h = str(item.get("info_hash") or "").lower()
            if ih_h:
                hist_updated[ih_h] = float(item.get("updated_at") or 0.0)

        items: list[tuple[float, str, Path | None, list[Path], int]] = []
        total_size = 0
        seen_hashes: set[str] = set()

        for ih, info in store.get_all_managed_torrents().items():
            seen_hashes.add(ih.lower())
            root_str = info.get("root") or ""
            save_str = info.get("save_path") or ""
            root_p = Path(root_str) if root_str else None
            files = [Path(f) for f in (info.get("files") or [])]
            if not files:
                save_hint = Path(save_str) if save_str else (root_p.parent if root_p else None)
                recovered, _sp = _extract_files_from_torrent_or_resume(store, resume_dir, ih, save_hint)
                files = recovered

            if files:
                sz = _sum_existing_files(files, allowed_roots)
                existing_files = [f for f in files if f.exists()]
                if not existing_files and (root_p is None or not root_p.exists()):
                    store.remove_managed_torrent(ih)
                    continue
            elif root_p is not None and root_p.exists() and root_p.is_file():
                if not any(_is_strictly_inside(root_p.resolve(), ar) for ar in allowed_roots):
                    continue
                sz = _get_path_size(root_p)
                existing_files = [root_p]
            else:
                if root_p is not None and not root_p.exists():
                    store.remove_managed_torrent(ih)
                continue

            total_size += sz
            updated_at = hist_updated.get(ih.lower(), 0.0)
            if updated_at <= 0.0:
                mtimes: list[float] = []
                for f in existing_files:
                    try:
                        mtimes.append(float(f.stat().st_mtime))
                    except OSError:
                        continue
                updated_at = max(mtimes) if mtimes else 0.0
            items.append((updated_at, ih.lower(), root_p, files, sz))

        if total_size <= quota_bytes:
            return 0

        # Самые старые неактивные раздачи удаляются первыми
        items.sort(key=lambda x: x[0])
        freed_total = 0
        for _ts, ih, _root_p, _files, sz in items:
            if total_size <= quota_bytes:
                break
            if active_ih and ih == active_ih:
                continue
            freed = delete_managed_torrent(store, ih, resume_dir=resume_dir)
            total_size = max(0, total_size - (freed or sz))
            freed_total += freed or sz
            logger.info("LRU-квота кэша: удалена старая раздача %s (освобождено %d байт)", ih, freed or sz)
        return freed_total
    finally:
        _QUOTA_LOCK.release()


def _parse_range_header(range_header: str, file_size: int) -> tuple[int, int] | None:
    if not range_header or not range_header.startswith("bytes="):
        return None
    spec = range_header[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    try:
        if start_s == "" and end_s != "":
            length = int(end_s)
            if length <= 0:
                return None
            start = max(0, file_size - length)
            end = file_size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s != "" else file_size - 1
            if start >= file_size or end < start:
                return None
            end = min(end, file_size - 1)
        return start, end
    except ValueError:
        return None


def create_app(
    port: int,
    data_dir: Path | None = None,
    download_dir: Path | None = None,
) -> web.Application:
    store = StateStore(PROJECT_ROOT, data_dir=data_dir, download_dir=download_dir)
    settings = store.get_settings()

    def _schedule_quota_check(ih: str | None) -> None:
        if int(store.get_settings().get("cache_quota_gb", 0) or 0) > 0:
            threading.Thread(
                target=enforce_cache_quota,
                kwargs={"store": store, "resume_dir": store.data_dir / "resume", "active_info_hash": ih},
                name="tvp_quota_check",
                daemon=True,
            ).start()

    def _on_download_path(
        ih: str,
        p: Path,
        files: list[Path] | None = None,
        save_path: Path | None = None,
    ) -> None:
        store.register_managed_download(p, info_hash=ih, files=files, save_path=save_path)
        _schedule_quota_check(ih)

    tm = TorrentManager(
        store.get_download_dir(),
        resume_dir=store.data_dir / "resume",
        on_download_path=_on_download_path,
        on_quota_tick=_schedule_quota_check,
    )
    tm.set_seeding_enabled(bool(settings.get("seeding_enabled", False)))
    tm.set_speed_limits(
        int(settings.get("download_limit_kbps", 0) or 0),
        int(settings.get("upload_limit_kbps", 0) or 0),
    )
    tm.set_network_settings(
        interface=str(settings.get("network_interface", "") or ""),
        listen_port=int(settings.get("listen_port", 6881) or 6881),
        encryption_mode=str(settings.get("encryption_mode", "enabled") or "enabled"),
    )

    app = web.Application(client_max_size=64 * 1024 * 1024)
    app["store"] = store
    app["torrent"] = tm

    async def on_startup(_: web.Application) -> None:
        await tm.start()
        if int(store.get_settings().get("cache_quota_gb", 0) or 0) > 0:
            threading.Thread(
                target=enforce_cache_quota,
                kwargs={"store": store, "resume_dir": tm.resume_dir, "active_info_hash": None},
                name="tvp_quota_startup",
                daemon=True,
            ).start()

    async def on_cleanup(_: web.Application) -> None:
        await tm.stop()
        if store.get_settings().get("cleanup_on_exit"):
            clear_managed_cache(store, tm)

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    async def handle_raw_file(request: web.Request) -> web.StreamResponse:
        ih = request.match_info["info_hash"].lower()
        file_index = int(request.match_info["file_index"])

        if tm.get_info_hash() != ih:
            raise web.HTTPNotFound(text="Раздача не активна")

        file_info = tm.get_file_info(file_index)
        if not file_info:
            raise web.HTTPNotFound(text="Файл не найден")

        file_size = int(file_info["size"])
        range_header = request.headers.get("Range")
        if range_header:
            parsed = _parse_range_header(range_header, file_size)
            if parsed is None:
                return web.Response(
                    status=416,
                    headers={"Content-Range": f"bytes */{file_size}"},
                )
            start, end = parsed
            status_code = 206
        else:
            start, end = 0, max(0, file_size - 1)
            status_code = 200

        content_length = (end - start + 1) if file_size > 0 else 0
        ext = Path(file_info["name"]).suffix.lower()
        content_type = MEDIA_CONTENT_TYPES.get(ext, "application/octet-stream")
        logger.debug("RAW %s file=%d range=%d-%d/%d len=%d", request.method, file_index, start, end, file_size, content_length)
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Type": content_type,
            "Content-Length": str(content_length),
        }
        if status_code == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

        if request.method == "HEAD":
            return web.Response(status=status_code, headers=headers)

        response = web.StreamResponse(status=status_code, headers=headers)
        await response.prepare(request)

        try:
            if file_size > 0:
                async for chunk in tm.iter_file_bytes(file_index, start, end):
                    await response.write(chunk)
            await response.write_eof()
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        except Exception as exc:
            logger.debug("Поток /api/raw прерван: %s", exc)
        return response

    app.router.add_get("/api/raw/{info_hash}/{file_index}", handle_raw_file)
    app.router.add_get("/api/raw/{info_hash}/{file_index}/{filename}", handle_raw_file)
    app.router.add_head("/api/raw/{info_hash}/{file_index}", handle_raw_file)
    app.router.add_head("/api/raw/{info_hash}/{file_index}/{filename}", handle_raw_file)

    return app


class EmbeddedBackendServer:
    """Фоновый aiohttp + libtorrent сервер для нативного десктопного приложения."""

    def __init__(
        self,
        port: int = 0,
        data_dir: Path | None = None,
        download_dir: Path | None = None,
    ) -> None:
        self.port = _find_free_port(port or 0)
        self.data_dir = data_dir
        self.download_dir = download_dir
        self.app: web.Application | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._runner: web.AppRunner | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._start_error: BaseException | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def store(self) -> StateStore:
        assert self.app is not None
        return self.app["store"]

    @property
    def torrent(self) -> TorrentManager:
        assert self.app is not None
        return self.app["torrent"]

    def start(self, timeout: float = 10.0) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._ready.clear()
        self._start_error = None
        self._thread = threading.Thread(target=self._run_thread, name="tvp_backend", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=timeout):
            raise RuntimeError("Таймаут запуска локального торрент-сервера")
        if self._start_error is not None:
            raise RuntimeError(f"Ошибка запуска локального сервера: {self._start_error}")

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            self.app = create_app(
                port=self.port,
                data_dir=self.data_dir,
                download_dir=self.download_dir,
            )
            self._runner = web.AppRunner(self.app, access_log=None)
            loop.run_until_complete(self._runner.setup())
            site = web.TCPSite(self._runner, "127.0.0.1", self.port)
            loop.run_until_complete(site.start())
            self._ready.set()
            loop.run_forever()
        except BaseException as exc:
            self._start_error = exc
            self._ready.set()
        finally:
            try:
                if self._runner is not None:
                    loop.run_until_complete(self._runner.cleanup())
            except Exception:
                pass
            loop.close()

    def call_async(self, coro: Coroutine[Any, Any, Any], timeout: float = 30.0) -> Any:
        if self._loop is None or not self._loop.is_running():
            raise RuntimeError("Фоновый сервер не запущен")
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=timeout)

    def call_sync(self, fn: Callable[..., Any], *args: Any, timeout: float = 10.0, **kwargs: Any) -> Any:
        """Выполняет синхронную функцию внутри потока asyncio-цикла backend-сервера."""
        if self._loop is None or not self._loop.is_running():
            return fn(*args, **kwargs)
        if threading.current_thread() is self._thread:
            return fn(*args, **kwargs)
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()

        def _invoke() -> None:
            try:
                fut.set_result(fn(*args, **kwargs))
            except BaseException as exc:
                fut.set_exception(exc)

        self._loop.call_soon_threadsafe(_invoke)
        return fut.result(timeout=timeout)

    def clear_cache_sync(self) -> int:
        assert self.app is not None
        tm = self.torrent
        store = self.store

        async def _do_clear() -> int:
            await tm.stop()
            freed = clear_managed_cache(store, tm)
            await tm.start()
            return freed

        return int(self.call_async(_do_clear(), timeout=20.0))

    def enforce_cache_quota_sync(self) -> int:
        assert self.app is not None
        return enforce_cache_quota(
            self.store,
            resume_dir=self.torrent.resume_dir,
            active_info_hash=self.call_sync(self.torrent.get_info_hash),
        )

    def raw_stream_url(self, info_hash: str, file_index: int, filename: str) -> str:
        safe_name = quote(filename or f"file_{file_index}.mkv", safe="._-")
        return f"{self.base_url}/api/raw/{info_hash.lower()}/{int(file_index)}/{safe_name}"

    def shutdown(self) -> None:
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self._thread = None
