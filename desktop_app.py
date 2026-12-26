"""Точка входа нативного Windows-приложения PlayTorr (.exe)."""

from __future__ import annotations

import argparse
import hashlib
import io
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication


def _app_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _resolve_default_dirs(base_dir: Path) -> tuple[Path, Path]:
    """Использует папки рядом с .exe, а при запрете записи (Program Files) — %LOCALAPPDATA%."""
    data_dir = base_dir / "data"
    download_dir = base_dir / "downloads"
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return data_dir, download_dir
    except OSError:
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        playtorr_root = Path(local_app) / "PlayTorr"
        legacy_root = Path(local_app) / "TorrentVideoP"
        # Подхватываем существующую папку TorrentVideoP, чтобы не потерять историю и кэш пользователя
        if not playtorr_root.exists() and legacy_root.exists():
            fallback_root = legacy_root
        else:
            fallback_root = playtorr_root
        return fallback_root / "data", fallback_root / "downloads"


class _LoggerStream:
    """Направляет stdout/stderr (при --noconsole) в единый RotatingFileHandler без лишних дескрипторов."""

    def __init__(self, target_logger: logging.Logger, level: int) -> None:
        self._logger = target_logger
        self._level = level

    def write(self, message: str) -> int:
        if not message:
            return 0
        for line in message.splitlines():
            stripped = line.rstrip()
            if stripped:
                self._logger.log(self._level, "%s", stripped)
        return len(message)

    def flush(self) -> None:
        return None


def _setup_streams_and_logging(data_dir: Path) -> None:
    """При сборке PyInstaller --noconsole sys.stdout/sys.stderr равны None."""
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / "app.log"
    handler = RotatingFileHandler(
        log_path,
        maxBytes=2 * 1024 * 1024,
        backupCount=2,
        encoding="utf-8",
    )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[handler],
        force=True,
    )
    stdio_logger = logging.getLogger("torrentvideop.stdio")
    if sys.stdout is None:
        sys.stdout = _LoggerStream(stdio_logger, logging.INFO)  # type: ignore[assignment]
    if sys.stderr is None:
        sys.stderr = _LoggerStream(stdio_logger, logging.WARNING)  # type: ignore[assignment]


def _instance_server_name(data_dir: Path) -> str:
    digest = hashlib.sha256(str(data_dir.resolve()).lower().encode("utf-8")).hexdigest()[:16]
    return f"TorrentVideoP_IPC_{digest}"


def _try_forward_to_running_instance(server_name: str, target: str | None) -> bool:
    """Если приложение уже запущено, передаёт ему target и возвращает True."""
    sock = QLocalSocket()
    sock.connectToServer(server_name)
    if not sock.waitForConnected(250):
        return False
    payload = (target or "__ACTIVATE__").encode("utf-8")
    sock.write(payload)
    sock.flush()
    sock.waitForBytesWritten(300)
    sock.disconnectFromServer()
    return True


def _start_single_instance_server(server_name: str, on_message) -> QLocalServer:
    QLocalServer.removeServer(server_name)
    server = QLocalServer()
    server.listen(server_name)

    def _on_new_connection() -> None:
        conn = server.nextPendingConnection()
        if conn is None:
            return

        def _read() -> None:
            data = bytes(conn.readAll()).decode("utf-8", errors="replace").strip()
            conn.disconnectFromServer()
            conn.deleteLater()
            on_message(None if data == "__ACTIVATE__" else data)

        conn.readyRead.connect(_read)
        if conn.bytesAvailable() > 0:
            _read()

    server.newConnection.connect(_on_new_connection)
    return server


def main() -> int:
    parser = argparse.ArgumentParser(description="PlayTorr — торрент-видеоплеер")
    parser.add_argument("target", nargs="?", default=None, help=".torrent, magnet: или видеофайл")
    parser.add_argument("--self-test", action="store_true", help="Проверка запуска движков без блокировки")
    parser.add_argument("--data-dir", type=str, default=None, help="Папка настроек и истории")
    parser.add_argument("--download-dir", type=str, default=None, help="Папка загрузок")
    args = parser.parse_args()

    base_dir = _app_base_dir()
    default_data, default_download = _resolve_default_dirs(base_dir)
    data_dir = Path(args.data_dir) if args.data_dir else default_data
    download_dir = Path(args.download_dir) if args.download_dir else default_download
    _setup_streams_and_logging(data_dir)
    logger = logging.getLogger("torrentvideop.desktop")

    qt_app = QApplication(sys.argv[:1])
    qt_app.setApplicationName("PlayTorr")

    ipc_server: QLocalServer | None = None
    if not args.self_test:
        server_name = _instance_server_name(data_dir)
        if _try_forward_to_running_instance(server_name, args.target):
            logger.info("Передано существующему экземпляру PlayTorr: %s", args.target or "activate")
            return 0

    from app import EmbeddedBackendServer
    from desktop.ui_main import MainWindow

    backend = EmbeddedBackendServer(port=0, data_dir=data_dir, download_dir=download_dir)
    backend.start()

    window = MainWindow(backend, startup_target=None if args.self_test else args.target)
    window.show()

    if not args.self_test:
        def _on_ipc_target(incoming: str | None) -> None:
            if window.isMinimized():
                window.showNormal()
            window.raise_()
            window.activateWindow()
            if incoming:
                window.open_target(incoming)

        ipc_server = _start_single_instance_server(_instance_server_name(data_dir), _on_ipc_target)
        # Сохраняем ссылку, чтобы GC не закрыл сервер
        qt_app._tvp_ipc_server = ipc_server  # type: ignore[attr-defined]

    if args.self_test:
        from desktop.icons import svg_pixmap

        result = {"ok": False, "mpv_version": "", "svg_ok": False, "backend_url": backend.base_url}

        def _check() -> None:
            try:
                window.ensure_mpv_started()
                ver = window.mpv.get_version()
                pix = svg_pixmap("play", 20)
                svg_ok = not pix.isNull()
                result["mpv_version"] = ver
                result["svg_ok"] = svg_ok
                result["ok"] = bool(ver) and svg_ok and backend.torrent.get_status().get("state") == "idle"
                logger.info("SELF_TEST: %s", result)
                (data_dir / "self_test.txt").write_text(
                    f"SELF_TEST_OK mpv={ver} svg=ok url={backend.base_url}\n" if result["ok"] else f"SELF_TEST_FAIL {result}\n",
                    encoding="utf-8",
                )
            except Exception as exc:
                logger.exception("SELF_TEST error")
                (data_dir / "self_test.txt").write_text(f"SELF_TEST_FAIL {exc}\n", encoding="utf-8")
            finally:
                window.close()
                qt_app.quit()

        QTimer.singleShot(350, _check)
        qt_app.exec()
        return 0 if result["ok"] else 1

    try:
        return qt_app.exec()
    finally:
        if ipc_server is not None:
            ipc_server.close()


if __name__ == "__main__":
    raise SystemExit(main())
