"""Комплексная финальная проверка стартового окна PlayTorr."""

from __future__ import annotations

import json
import time
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from app import EmbeddedBackendServer
from backend.state_store import local_history_key
from desktop.start_view import poster_path_for_key
from desktop.styles import APP_QSS
from desktop.ui_main import MainWindow


def _make_window(tmp_path: Path) -> tuple[QApplication, EmbeddedBackendServer, MainWindow]:
    app = QApplication.instance() or QApplication([])
    backend = EmbeddedBackendServer(port=0, data_dir=tmp_path / "data", download_dir=tmp_path / "dl")
    backend.start()
    win = MainWindow(backend)
    win._mpv_started = True
    return app, backend, win


def test_history_sizes_0_1_100(tmp_path: Path) -> None:
    app, backend, win = _make_window(tmp_path)
    try:
        win.show()
        app.processEvents()

        # 0 записей
        assert not win.history_empty_card.isHidden()
        assert win.history_section.isHidden()
        assert win.continue_card.isHidden()

        # 1 незавершённая запись
        ih0 = f"{1:040d}"
        backend.store.update_progress(
            ih0,
            "Single.Show.S01E01.1080p.WEB-DL.mkv",
            position_sec=120.0,
            duration_sec=1800.0,
            magnet_or_source=f"magnet:?xt=urn:btih:{ih0}",
            source_kind="magnet",
            episode_progress=0.5,
            episodes_count=10,
        )
        win._refresh_history()
        app.processEvents()
        assert win.history_empty_card.isHidden()
        assert not win.continue_card.isHidden()
        assert win.history_section.isHidden()
        assert win.history_filter_bar.isHidden()

        # 100 записей (99 дополнительных)
        for i in range(2, 101):
            ih = f"{i:040d}"
            backend.store.update_progress(
                ih,
                f"Show.{i}.S01E{(i % 12) + 1:02d}.1080p.WEB-DL.mkv",
                position_sec=60.0 + i,
                duration_sec=2400.0,
                magnet_or_source=f"magnet:?xt=urn:btih:{ih}",
                source_kind="magnet",
                episode_progress=1.0 if i % 2 == 0 else 0.4,
                episodes_count=12,
            )
        win._refresh_history()
        app.processEvents()
        assert not win.continue_card.isHidden()
        assert not win.history_filter_bar.isHidden()
        assert win.history_list.count() == 99
    finally:
        win.close()
        app.processEvents()
        backend.shutdown()


def test_long_titles_and_min_window_size(tmp_path: Path) -> None:
    app, backend, win = _make_window(tmp_path)
    try:
        long_title = (
            "Very.Long.Series.Name." * 10
            + "S02E05.2160p.UHD.BluRay.REMUX.DV.HDR10.x265.DTS-HD.MA.7.1.mkv"
        )
        assert len(long_title) > 200
        ih1 = f"{11:040d}"
        ih2 = f"{12:040d}"
        backend.store.update_progress(
            ih1,
            long_title,
            position_sec=300.0,
            duration_sec=2400.0,
            magnet_or_source=f"magnet:?xt=urn:btih:{ih1}",
            source_kind="magnet",
            episode_progress=0.35,
            episodes_count=24,
        )
        backend.store.update_progress(
            ih2,
            long_title + ".PART2",
            position_sec=900.0,
            duration_sec=2400.0,
            magnet_or_source=f"magnet:?xt=urn:btih:{ih2}",
            source_kind="magnet",
            episode_progress=1.0,
            episodes_count=24,
        )
        win._refresh_history()
        win.resize(780, 480)
        win.show()
        app.processEvents()
        assert win.width() == 780
        assert win.height() == 480
        assert win.minimumSizeHint().width() <= 780
    finally:
        win.close()
        app.processEvents()
        backend.shutdown()


def test_disconnected_download_dir_keeps_history(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    data_dir = tmp_path / "data"
    default_dl = tmp_path / "dl"
    data_dir.mkdir(parents=True, exist_ok=True)
    # Создаём обычный файл, чтобы путь <blocker>/downloads гарантированно бросал OSError при mkdir
    blocker = tmp_path / "blocker_file"
    blocker.write_bytes(b"not a dir")
    bad_dl = blocker / "downloads"

    ih1 = f"{21:040d}"
    ih2 = f"{22:040d}"
    state = {
        "settings": {"download_dir": str(bad_dl)},
        "history": {
            ih1: {
                "info_hash": ih1,
                "name": "Saved.One.S01E01.mkv",
                "position_sec": 100.0,
                "duration_sec": 1000.0,
                "magnet_or_source": f"magnet:?xt=urn:btih:{ih1}",
                "source_kind": "magnet",
                "updated_at": time.time(),
            },
            ih2: {
                "info_hash": ih2,
                "name": "Saved.Two.2024.mkv",
                "position_sec": 200.0,
                "duration_sec": 2000.0,
                "magnet_or_source": f"magnet:?xt=urn:btih:{ih2}",
                "source_kind": "magnet",
                "updated_at": time.time() - 10,
            },
        },
        "managed_downloads": [],
        "managed_torrents": {},
    }
    (data_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")

    backend = EmbeddedBackendServer(port=0, data_dir=data_dir, download_dir=default_dl)
    backend.start()
    win = MainWindow(backend)
    win._mpv_started = True
    try:
        win.show()
        app.processEvents()
        hist = backend.store.get_history()
        assert len(hist) == 2
        assert "Кэш:" in win.lbl_footer_cache.text()
    finally:
        win.close()
        app.processEvents()
        backend.shutdown()


def test_delete_from_continue_card_and_list_with_and_without_files(tmp_path: Path, monkeypatch) -> None:
    app, backend, win = _make_window(tmp_path)
    monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: QMessageBox.StandardButton.Yes)
    try:
        dl_dir = backend.store.get_download_dir()

        def _seed_entry(idx: int, ts: float, completed: bool = False) -> tuple[str, Path, Path]:
            ih = f"{30 + idx:040d}"
            folder = dl_dir / f"Release_{idx}"
            folder.mkdir(parents=True, exist_ok=True)
            vfile = folder / f"Ep{idx}.mkv"
            vfile.write_bytes(b"x" * 1024)
            backend.store.update_progress(
                ih,
                f"Release.{idx}.S01E01.mkv",
                position_sec=100.0,
                duration_sec=1200.0,
                magnet_or_source=f"magnet:?xt=urn:btih:{ih}",
                source_kind="magnet",
                completed=completed,
                episode_progress=1.0,
            )
            backend.store.register_managed_download(
                folder,
                info_hash=ih,
                files=[vfile],
                save_path=dl_dir,
            )
            backend.store._state["history"][ih]["updated_at"] = ts
            poster = poster_path_for_key(backend.store.data_dir, ih)
            assert poster is not None
            poster.parent.mkdir(parents=True, exist_ok=True)
            poster.write_bytes(b"jpg")
            return ih, folder, poster

        ih_card_keep, folder_card_keep, poster_card_keep = _seed_entry(1, 500.0)
        ih_card_del, folder_card_del, poster_card_del = _seed_entry(2, 400.0)
        ih_list_keep, folder_list_keep, poster_list_keep = _seed_entry(3, 300.0, completed=True)
        ih_list_del, folder_list_del, poster_list_del = _seed_entry(4, 200.0, completed=True)

        win._refresh_history()
        app.processEvents()

        # 1. Удаление из ContinueCard без файлов
        assert win._continue_entry_data is not None
        assert win._continue_entry_data["info_hash"] == ih_card_keep
        win._remove_history_item(win._continue_entry_data, delete_files=False)
        assert backend.store.get_progress(ih_card_keep) is None
        assert not poster_card_keep.exists()
        assert folder_card_keep.exists()

        # 2. Удаление из ContinueCard с файлами
        assert win._continue_entry_data is not None
        assert win._continue_entry_data["info_hash"] == ih_card_del
        win._remove_history_item(win._continue_entry_data, delete_files=True)
        assert backend.store.get_progress(ih_card_del) is None
        assert not poster_card_del.exists()
        assert not folder_card_del.exists()

        # 3. Удаление из списка истории без файлов
        li_keep = win.history_list.item(0)
        assert li_keep is not None
        data_keep = li_keep.data(Qt.ItemDataRole.UserRole)
        assert data_keep["info_hash"] == ih_list_keep
        win._remove_history_item(data_keep, delete_files=False)
        assert backend.store.get_progress(ih_list_keep) is None
        assert not poster_list_keep.exists()
        assert folder_list_keep.exists()

        # 4. Удаление из списка истории с файлами
        li_del = win.history_list.item(0)
        assert li_del is not None
        data_del = li_del.data(Qt.ItemDataRole.UserRole)
        assert data_del["info_hash"] == ih_list_del
        win._remove_history_item(data_del, delete_files=True)
        assert backend.store.get_progress(ih_list_del) is None
        assert not poster_list_del.exists()
        assert not folder_list_del.exists()
    finally:
        win.close()
        app.processEvents()
        backend.shutdown()


def test_tab_navigation_and_visible_focus_styles(tmp_path: Path) -> None:
    # Проверяем наличие :focus правил в APP_QSS
    for selector in (
        "QPushButton:focus",
        "QPushButton#primaryBtn:focus",
        "QPushButton#actionTileBtn:focus",
        "QPushButton#filterChip:focus",
        "QPushButton#dangerBtn:focus",
        "QPushButton#iconBtn:focus",
        "QListWidget#historyList:focus",
    ):
        assert selector in APP_QSS, f"Отсутствует стиль видимого фокуса: {selector}"

    app, backend, win = _make_window(tmp_path)
    try:
        d1 = tmp_path / "show_a"
        d2 = tmp_path / "show_b"
        d1.mkdir()
        d2.mkdir()
        v1 = d1 / "ShowA.S01E01.mkv"
        v2 = d2 / "ShowB.S01E01.mkv"
        v1.write_bytes(b"\x00" * 16)
        v2.write_bytes(b"\x00" * 16)
        backend.store.update_progress(
            local_history_key(v1), v1.name, position_sec=60.0, duration_sec=600.0,
            magnet_or_source=str(v1), source_kind="local",
        )
        backend.store.update_progress(
            local_history_key(v2), v2.name, position_sec=120.0, duration_sec=600.0,
            magnet_or_source=str(v2), source_kind="local",
        )
        win._refresh_history()
        win.show()
        win.activateWindow()
        win.start_magnet_input.setFocus()
        app.processEvents()

        visited = set()
        for _ in range(25):
            fw = win.focusWidget() or app.focusWidget()
            if fw is not None:
                visited.add(fw)
            win.focusNextChild()
            app.processEvents()

        expected = {
            win.start_magnet_input,
            win.btn_start_go,
            win.btn_start_pick_file,
            win.continue_card.btn_continue,
            win.history_list,
            win.btn_open_dl,
        }
        missing = [w.objectName() or type(w).__name__ for w in expected if w not in visited]
        assert not missing, f"Tab-навигация не дошла до виджетов: {missing}"
    finally:
        win.close()
        app.processEvents()
        backend.shutdown()
