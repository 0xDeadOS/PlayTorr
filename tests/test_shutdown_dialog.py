"""Тесты компактного диалога завершения работы при закрытии окна."""

from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtWidgets import QApplication

from app import EmbeddedBackendServer
from desktop.start_view import ShutdownDialog
from desktop.ui_main import MainWindow


def _make_window(tmp_path: Path) -> tuple[QApplication, EmbeddedBackendServer, MainWindow]:
    app = QApplication.instance() or QApplication([])
    backend = EmbeddedBackendServer(port=0, data_dir=tmp_path / "data", download_dir=tmp_path / "dl")
    backend.start()
    win = MainWindow(backend)
    win._mpv_started = True
    return app, backend, win


def test_shutdown_status_text_variants(tmp_path: Path) -> None:
    _app, backend, win = _make_window(tmp_path)
    try:
        win._source_kind = ""
        backend.store.update_settings(cleanup_on_exit=False)
        assert win._shutdown_status_text() == "Завершение работы…"

        win._source_kind = "torrent"
        assert win._shutdown_status_text() == "Сохранение прогресса и данных раздачи…"

        backend.store.update_settings(cleanup_on_exit=True)
        assert win._shutdown_status_text() == "Сохранение и очистка кэша…"
    finally:
        win.close()
        backend.shutdown()


def test_fast_close_does_not_show_dialog(tmp_path: Path) -> None:
    app, backend, win = _make_window(tmp_path)
    win.show()
    app.processEvents()

    calls: list[str] = []
    win.mpv.stop = lambda: calls.append("mpv.stop")
    orig_shutdown = backend.shutdown
    win.backend.shutdown = lambda: (calls.append("backend.shutdown"), orig_shutdown())

    win.close()
    app.processEvents()

    assert calls == ["mpv.stop", "backend.shutdown"]
    assert win._shutdown_dialog is None


def test_slow_close_shows_and_closes_dialog(tmp_path: Path) -> None:
    app, backend, win = _make_window(tmp_path)
    win.show()
    app.processEvents()

    seen_texts: list[str] = []
    orig_show = ShutdownDialog.show

    def _spy_show(self: ShutdownDialog) -> None:
        seen_texts.append(self.lbl_status.text())
        orig_show(self)

    ShutdownDialog.show = _spy_show  # type: ignore[method-assign]
    try:
        orig_shutdown = backend.shutdown
        win.backend.shutdown = lambda: (time.sleep(0.32), orig_shutdown())
        win.close()
        app.processEvents()
    finally:
        ShutdownDialog.show = orig_show  # type: ignore[method-assign]

    assert seen_texts == ["Завершение работы…"]
    assert win._shutdown_dialog is None
