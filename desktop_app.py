"""Точка входа нативного Windows-приложения TorrentVideoP (.exe)."""

from __future__ import annotations

import argparse
import io
import logging
import sys
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication


def _app_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _setup_streams_and_logging(data_dir: Path) -> None:
    """При сборке PyInstaller --noconsole sys.stdout/sys.stderr равны None."""
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / "app.log"
    if sys.stdout is None:
        try:
            sys.stdout = open(log_path, "a", encoding="utf-8", buffering=1)
        except OSError:
            sys.stdout = io.StringIO()
    if sys.stderr is None:
        try:
            sys.stderr = open(log_path, "a", encoding="utf-8", buffering=1)
        except OSError:
            sys.stderr = io.StringIO()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8")],
        force=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="TorrentVideoP — торрент-видеоплеер")
    parser.add_argument("target", nargs="?", default=None, help=".torrent, magnet: или видеофайл")
    parser.add_argument("--self-test", action="store_true", help="Проверка запуска движков без блокировки")
    parser.add_argument("--data-dir", type=str, default=None, help="Папка настроек и истории")
    parser.add_argument("--download-dir", type=str, default=None, help="Папка загрузок")
    args = parser.parse_args()

    base_dir = _app_base_dir()
    data_dir = Path(args.data_dir) if args.data_dir else base_dir / "data"
    download_dir = Path(args.download_dir) if args.download_dir else base_dir / "downloads"
    _setup_streams_and_logging(data_dir)
    logger = logging.getLogger("torrentvideop.desktop")

    from app import EmbeddedBackendServer
    from desktop.ui_main import MainWindow

    backend = EmbeddedBackendServer(port=0, data_dir=data_dir, download_dir=download_dir)
    backend.start()

    qt_app = QApplication(sys.argv[:1])
    qt_app.setApplicationName("TorrentVideoP")

    window = MainWindow(backend, startup_target=None if args.self_test else args.target)
    window.show()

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

    return qt_app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
