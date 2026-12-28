"""Тесты передачи больших (> 2 ГБ) размеров кэша в SettingsDialog."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QApplication, QMessageBox

from app import EmbeddedBackendServer
from desktop.dialogs import SettingsDialog


def test_settings_dialog_handles_cache_size_over_2gb(tmp_path: Path, monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    backend = EmbeddedBackendServer(port=0, data_dir=tmp_path / "data", download_dir=tmp_path / "dl")
    backend.start()
    dlg = SettingsDialog(backend)
    try:
        big_size = 15 * (1024 ** 3)  # 15 ГБ (> INT32_MAX)
        dlg.cacheSizeReady.emit(big_size)
        app.processEvents()
        assert dlg._last_cache_size_bytes == big_size
        assert dlg.cache_lbl.text() == "15.0 ГБ"

        seen_msg: list[str] = []
        monkeypatch.setattr(
            QMessageBox,
            "information",
            lambda _parent, _title, text: seen_msg.append(str(text)),
        )
        dlg.cacheCleared.emit(big_size, "")
        app.processEvents()
        assert seen_msg == ["Кэш очищен. Освобождено: 15.0 ГБ"]
    finally:
        dlg.close()
        backend.shutdown()
