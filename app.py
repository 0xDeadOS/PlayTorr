"""Локальный HTTP-сервер последовательного стриминга торрентов для десктопного приложения."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import socket
import sys
import threading
from pathlib import Path
from typing import Any, Coroutine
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


def _get_dir_size(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for root, _, files in os.walk(path):
        for fname in files:
            try:
                total += os.path.getsize(os.path.join(root, fname))
            except OSError:
                continue
    return total


def _clear_dir_contents(path: Path) -> int:
    freed = _get_dir_size(path)
    if not path.exists():
        path.mkdir(parents=True, exist_ok=True)
        return 0
    for entry in path.iterdir():
        try:
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
        except OSError:
            continue
    return freed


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
    tm = TorrentManager(store.get_download_dir(), resume_dir=store.data_dir / "resume")
    tm.set_seeding_enabled(bool(store.get_settings().get("seeding_enabled", False)))

    app = web.Application(client_max_size=64 * 1024 * 1024)
    app["store"] = store
    app["torrent"] = tm

    async def on_startup(_: web.Application) -> None:
        await tm.start()

    async def on_cleanup(_: web.Application) -> None:
        await tm.stop()
        if store.get_settings().get("cleanup_on_exit"):
            _clear_dir_contents(store.get_download_dir())
            tm.clear_resume_data()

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

    def clear_cache_sync(self) -> int:
        assert self.app is not None
        tm = self.torrent
        store = self.store

        async def _do_clear() -> int:
            await tm.stop()
            freed = _clear_dir_contents(store.get_download_dir())
            tm.clear_resume_data()
            await tm.start()
            return freed

        return int(self.call_async(_do_clear(), timeout=20.0))

    def raw_stream_url(self, info_hash: str, file_index: int, filename: str) -> str:
        safe_name = quote(filename or f"file_{file_index}.mkv", safe="._-")
        return f"{self.base_url}/api/raw/{info_hash.lower()}/{int(file_index)}/{safe_name}"

    def shutdown(self) -> None:
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self._thread = None
