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
logger = logging.getLogger("torrentvideop")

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


def _collect_fastresume_targets(resume_dir: Path | None) -> list[Path]:
    """Извлекает корневые пути раздач из сохранённых .fastresume файлов."""
    if resume_dir is None or not resume_dir.is_dir():
        return []
    import libtorrent as lt

    targets: list[Path] = []
    for p in resume_dir.glob("*.fastresume"):
        try:
            params = lt.read_resume_data(p.read_bytes())
            save_path = Path(str(params.save_path)).resolve() if params.save_path else None
            if not save_path:
                continue
            ti = params.ti
            if ti is None:
                continue
            fs = ti.files()
            if fs.num_files() <= 0:
                continue
            first_rel = fs.file_path(0).replace("\\", "/")
            top = first_rel.split("/", 1)[0]
            if top and top not in (".", ".."):
                candidate = (save_path / top).resolve()
                if _is_strictly_inside(candidate, save_path):
                    targets.append(candidate)
        except Exception:
            continue
    return targets


def _collect_managed_cache_targets(store: StateStore, resume_dir: Path | None = None) -> list[Path]:
    """Собирает только те файлы/папки, которые принадлежат самому TorrentVideoP."""
    dl_dir = store.get_download_dir().resolve()
    candidates: list[Path] = []
    candidates.extend(store.get_managed_downloads())
    candidates.extend(_collect_fastresume_targets(resume_dir))

    # Служебные .parts-файлы libtorrent внутри текущей папки загрузок
    if dl_dir.is_dir():
        try:
            for entry in dl_dir.iterdir():
                if entry.is_file() and entry.name.lower().endswith(".parts"):
                    candidates.append(entry.resolve())
        except OSError:
            pass

    allowed_roots = [dl_dir, store.default_download_dir.resolve()]
    unique: list[Path] = []
    seen: set[str] = set()
    for cand in candidates:
        try:
            res = cand.resolve()
        except OSError:
            continue
        if res.name.lower().endswith(".parts") and _is_strictly_inside(res, dl_dir):
            pass
        elif not any(_is_strictly_inside(res, root) for root in allowed_roots):
            continue
        key = os.path.normcase(str(res))
        if key not in seen:
            seen.add(key)
            unique.append(res)
    return unique


def get_managed_cache_size(store: StateStore, resume_dir: Path | None = None) -> int:
    """Возвращает суммарный размер только управляемых кэш-файлов плеера."""
    total = 0
    for target in _collect_managed_cache_targets(store, resume_dir=resume_dir):
        total += _get_path_size(target)
    return total


def delete_managed_path(target: Path, allowed_roots: list[Path]) -> int:
    """Безопасно удаляет один управляемый файл или папку раздачи."""
    try:
        res = target.resolve()
    except OSError:
        return 0
    if not res.exists():
        return 0
    if not any(_is_strictly_inside(res, root) for root in allowed_roots):
        logger.warning("Пропущено небезопасное удаление вне папки загрузок: %s", res)
        return 0
    freed = _get_path_size(res)
    try:
        if res.is_dir():
            shutil.rmtree(res, ignore_errors=True)
        else:
            res.unlink(missing_ok=True)
    except OSError:
        return 0
    return freed


def clear_managed_cache(store: StateStore, tm: TorrentManager) -> int:
    """Удаляет только кэш раздач плеера, не затрагивая посторонние файлы пользователя."""
    targets = _collect_managed_cache_targets(store, resume_dir=tm.resume_dir)
    allowed_roots = [store.get_download_dir().resolve(), store.default_download_dir.resolve()]
    freed = 0
    for target in targets:
        freed += delete_managed_path(target, allowed_roots)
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
    if quota_bytes_override is not None:
        quota_bytes = int(quota_bytes_override)
    else:
        quota_gb = int(store.get_settings().get("cache_quota_gb", 0) or 0)
        quota_bytes = quota_gb * (1024 ** 3)
    if quota_bytes <= 0:
        return 0

    dl_dir = store.get_download_dir().resolve()
    allowed_roots = [dl_dir, store.default_download_dir.resolve()]
    active_ih = (active_info_hash or "").strip().lower()

    path_to_meta: dict[str, tuple[str, float]] = {}
    for item in store.get_history():
        mp = item.get("managed_path")
        if not mp:
            continue
        try:
            norm = os.path.normcase(str(Path(str(mp)).resolve()))
        except OSError:
            continue
        path_to_meta[norm] = (
            str(item.get("info_hash") or "").lower(),
            float(item.get("updated_at") or 0.0),
        )

    items: list[tuple[float, str, Path, int]] = []
    total_size = 0
    for target in store.get_managed_downloads():
        try:
            res = target.resolve()
        except OSError:
            continue
        if not res.exists():
            store.remove_managed_download(res)
            continue
        if not any(_is_strictly_inside(res, root) for root in allowed_roots):
            continue
        sz = _get_path_size(res)
        total_size += sz
        norm = os.path.normcase(str(res))
        ih, updated_at = path_to_meta.get(norm, ("", 0.0))
        if updated_at <= 0.0:
            try:
                updated_at = float(res.stat().st_mtime)
            except OSError:
                updated_at = 0.0
        items.append((updated_at, ih, res, sz))

    if total_size <= quota_bytes:
        return 0

    # Самые старые неактивные раздачи удаляются первыми
    items.sort(key=lambda x: x[0])
    freed_total = 0
    for _ts, ih, res, sz in items:
        if total_size <= quota_bytes:
            break
        if active_ih and ih == active_ih:
            continue
        freed = delete_managed_path(res, allowed_roots)
        if freed > 0 or not res.exists():
            store.remove_managed_download(res)
            if resume_dir is not None and ih and not ih.startswith("local:"):
                (resume_dir / f"{ih}.fastresume").unlink(missing_ok=True)
            total_size = max(0, total_size - (freed or sz))
            freed_total += freed or sz
            logger.info("LRU-квота кэша: удалена старая раздача %s (освобождено %d байт)", res, freed or sz)
    return freed_total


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

    def _on_download_path(ih: str, p: Path) -> None:
        store.register_managed_download(p, info_hash=ih)
        if int(store.get_settings().get("cache_quota_gb", 0) or 0) > 0:
            threading.Thread(
                target=enforce_cache_quota,
                kwargs={"store": store, "resume_dir": store.data_dir / "resume", "active_info_hash": ih},
                name="tvp_quota_check",
                daemon=True,
            ).start()

    tm = TorrentManager(
        store.get_download_dir(),
        resume_dir=store.data_dir / "resume",
        on_download_path=_on_download_path,
    )
    tm.set_seeding_enabled(bool(settings.get("seeding_enabled", False)))
    tm.set_speed_limits(
        int(settings.get("download_limit_kbps", 0) or 0),
        int(settings.get("upload_limit_kbps", 0) or 0),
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
