"""Тесты снятия, отображения и удаления кадров постера на карточке «Продолжить»."""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from app import EmbeddedBackendServer
from backend.state_store import local_history_key
from desktop.playback_controller import POSTER_CAPTURE_INTERVAL_SEC
from desktop.start_view import delete_poster_for_key, poster_path_for_key
from desktop.ui_main import MainWindow


def _make_window(tmp_path: Path) -> tuple[QApplication, EmbeddedBackendServer, MainWindow]:
    app = QApplication.instance() or QApplication([])
    backend = EmbeddedBackendServer(port=0, data_dir=tmp_path / "data", download_dir=tmp_path / "dl")
    backend.start()
    win = MainWindow(backend)
    win._mpv_started = True
    return app, backend, win


def _write_test_jpeg(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = QImage(320, 180, QImage.Format.Format_RGB32)
    img.fill(QColor("#2c6fbb"))
    assert img.save(str(path), "JPG")


def test_poster_path_for_key_normalization(tmp_path: Path) -> None:
    assert poster_path_for_key(tmp_path, "") is None
    assert poster_path_for_key(tmp_path, "   ") is None

    ih_upper = "ABCDEF1234567890"
    p_upper = poster_path_for_key(tmp_path, ih_upper)
    p_lower = poster_path_for_key(tmp_path, ih_upper.lower())
    expected_digest = hashlib.sha1(ih_upper.lower().encode("utf-8")).hexdigest()
    assert p_upper == tmp_path / "posters" / f"{expected_digest}.jpg"
    assert p_upper == p_lower

    raw_local = r"local:C:\Shows\Ep01.mkv"
    norm_local = f"local:{os.path.normcase(raw_local[6:])}"
    expected_local_digest = hashlib.sha1(norm_local.encode("utf-8")).hexdigest()
    p_local = poster_path_for_key(tmp_path, raw_local)
    assert p_local == tmp_path / "posters" / f"{expected_local_digest}.jpg"


def test_capture_guards_and_throttle(tmp_path: Path) -> None:
    _app, backend, win = _make_window(tmp_path)
    try:
        calls: list[tuple[str, bool]] = []
        win.mpv.screenshot_to_file = lambda path, wait=False, timeout=1.5: (calls.append((path, wait)), True)[1]

        ih = "a" * 40
        win._mode = "player"
        win._source_kind = "torrent"
        win._info_hash = ih
        win._source_key = f"{ih}:0"
        win.mpv.position = 30.0

        # До загрузки файла — не снимаем
        win._file_loaded_for_key = ""
        assert win._capture_poster_frame(force=False) is False
        assert calls == []

        # Во время ожидания авто-перемотки — не снимаем
        win._file_loaded_for_key = win._source_key
        win._pending_resume_sec = 120.0
        assert win._capture_poster_frame(force=False) is False
        assert calls == []

        # В первые 5 секунд — не снимаем
        win._pending_resume_sec = None
        win.mpv.position = 4.9
        assert win._capture_poster_frame(force=True) is False
        assert calls == []

        # После 5 секунд — первый снимок проходит
        win.mpv.position = 5.0
        assert win._capture_poster_frame(force=False) is True
        expected_path = str(poster_path_for_key(backend.store.data_dir, ih))
        assert calls == [(expected_path, False)]

        # Повторный периодический снимок раньше минуты — пропускается
        assert win._capture_poster_frame(force=False) is False
        assert len(calls) == 1

        # Через минуту — снова разрешён
        win._last_poster_capture_at = time.monotonic() - (POSTER_CAPTURE_INTERVAL_SEC + 1.0)
        assert win._capture_poster_frame(force=False) is True
        assert len(calls) == 2

        # Смена серии/источника — снимаем сразу без ожидания минуты
        win._source_key = f"{ih}:1"
        win._file_loaded_for_key = win._source_key
        assert win._capture_poster_frame(force=False) is True
        assert len(calls) == 3

        # На паузе снимаем принудительно
        win._on_pause_changed(True)
        assert len(calls) == 4
        assert calls[-1] == (expected_path, False)

        # На go_home снимаем принудительно с wait=True
        win.go_home()
        assert len(calls) == 5
        assert calls[-1] == (expected_path, True)
    finally:
        win.close()
        backend.shutdown()


def test_capture_error_does_not_break_playback_or_go_home(tmp_path: Path) -> None:
    _app, backend, win = _make_window(tmp_path)
    try:
        def _boom(path: str, wait: bool = False, timeout: float = 1.5) -> bool:
            raise RuntimeError("mpv ipc error")

        win.mpv.screenshot_to_file = _boom
        ih = "b" * 40
        win._mode = "player"
        win._source_kind = "torrent"
        win._info_hash = ih
        win._source_key = f"{ih}:0"
        win._file_loaded_for_key = win._source_key
        win.mpv.position = 42.0

        assert win._capture_poster_frame(force=True) is False
        win._on_pause_changed(True)
        win.go_home()
        assert win._mode == "start"
    finally:
        win.close()
        backend.shutdown()


def test_continue_card_poster_and_placeholder(tmp_path: Path) -> None:
    app, backend, win = _make_window(tmp_path)
    try:
        ih = "c" * 40
        backend.store.update_progress(
            ih,
            "Poster.Show.S01E02.1080p",
            episode_file_index=1,
            episode_name="Poster.Show.S01E02.mkv",
            position_sec=120.0,
            duration_sec=1500.0,
            magnet_or_source=f"magnet:?xt=urn:btih:{ih}",
            source_kind="magnet",
        )
        poster_file = poster_path_for_key(backend.store.data_dir, ih)
        assert poster_file is not None

        # Без файла — нейтральная заглушка
        win._refresh_history()
        app.processEvents()
        assert not win.continue_card.isHidden()
        assert win.continue_card.poster_preview.has_poster() is False

        # С битым файлом — тоже заглушка
        poster_file.parent.mkdir(parents=True, exist_ok=True)
        poster_file.write_bytes(b"not a valid jpeg")
        win._refresh_history()
        assert win.continue_card.poster_preview.has_poster() is False

        # С валидным JPEG — кадр загружен
        _write_test_jpeg(poster_file)
        win._refresh_history()
        assert win.continue_card.poster_preview.has_poster() is True
    finally:
        win.close()
        backend.shutdown()


def test_remove_history_item_deletes_posters(tmp_path: Path) -> None:
    _app, backend, win = _make_window(tmp_path)
    try:
        # Одиночная запись
        ih = "d" * 40
        backend.store.update_progress(
            ih,
            "Single.Movie.2024",
            position_sec=90.0,
            duration_sec=6000.0,
            magnet_or_source=f"magnet:?xt=urn:btih:{ih}",
            source_kind="magnet",
        )
        p_single = poster_path_for_key(backend.store.data_dir, ih)
        assert p_single is not None
        _write_test_jpeg(p_single)
        assert p_single.is_file()

        win._remove_history_item({"info_hash": ih, "name": "Single.Movie.2024"}, delete_files=False)
        assert not p_single.exists()

        # Сгруппированная локальная папка
        ep1 = tmp_path / "ep1.mkv"
        ep2 = tmp_path / "ep2.mkv"
        ep1.write_bytes(b"\x00" * 8)
        ep2.write_bytes(b"\x00" * 8)
        k1 = local_history_key(ep1)
        k2 = local_history_key(ep2)
        for k, fp in ((k1, ep1), (k2, ep2)):
            backend.store.update_progress(
                k,
                fp.name,
                position_sec=30.0,
                duration_sec=600.0,
                magnet_or_source=str(fp.resolve()),
                source_kind="local",
            )
        p1 = poster_path_for_key(backend.store.data_dir, k1)
        p2 = poster_path_for_key(backend.store.data_dir, k2)
        assert p1 is not None and p2 is not None
        _write_test_jpeg(p1)
        _write_test_jpeg(p2)

        win._remove_history_item(
            {"info_hash": k1, "name": "Show", "_grouped_local_keys": [k1, k2]},
            delete_files=False,
        )
        assert not p1.exists()
        assert not p2.exists()

        # delete_poster_for_key безопасен при пустом ключе и отсутствующем файле
        delete_poster_for_key(backend.store.data_dir, "")
        delete_poster_for_key(backend.store.data_dir, "e" * 40)
    finally:
        win.close()
        backend.shutdown()


def test_close_event_captures_poster_before_mpv_stop(tmp_path: Path) -> None:
    app, backend, win = _make_window(tmp_path)
    win.show()
    app.processEvents()

    ih = "f" * 40
    win._mode = "player"
    win._source_kind = "torrent"
    win._info_hash = ih
    win._source_key = f"{ih}:0"
    win._file_loaded_for_key = win._source_key
    win.mpv.position = 25.0

    events: list[tuple] = []
    win.mpv.screenshot_to_file = lambda path, wait=False, timeout=1.5: (
        events.append(("screenshot", path, wait)),
        True,
    )[1]
    win.mpv.stop = lambda: events.append(("mpv.stop",))

    win.close()
    app.processEvents()

    expected_path = str(poster_path_for_key(backend.store.data_dir, ih))
    assert events == [("screenshot", expected_path, True), ("mpv.stop",)]
    backend.shutdown()


def test_active_session_card_matches_continue_style_and_dedupes_recent(tmp_path: Path) -> None:
    app, backend, win = _make_window(tmp_path)
    try:
        video = tmp_path / "Harry.Potter.S01E01.1080p.mkv"
        video.write_bytes(b"\x00" * 16)
        k_vid = local_history_key(video)
        backend.store.update_progress(
            k_vid,
            video.name,
            position_sec=23.0,
            duration_sec=3689.0,
            magnet_or_source=str(video.resolve()),
            source_kind="local",
        )
        poster_file = poster_path_for_key(backend.store.data_dir, k_vid)
        assert poster_file is not None
        _write_test_jpeg(poster_file)

        win.mpv.screenshot_to_file = lambda path, wait=False, timeout=1.5: True
        win._mode = "player"
        win._source_kind = "local"
        win._local_path = video.resolve()
        win._source_key = k_vid
        win._file_loaded_for_key = k_vid
        win.mpv.position = 23.0
        win.mpv.duration = 3689.0

        win.go_home()
        app.processEvents()

        assert win.continue_card.isHidden()
        assert not win.active_session_card.isHidden()
        assert win.active_session_card.poster_preview.has_poster() is True
        assert win.active_session_card.lbl_title.text() == "Harry Potter"
        assert win.active_session_card.lbl_episode.text() == "Сезон 1 · серия 1"
        assert win.active_session_card.btn_resume.text() == "Вернуться к 00:23"
        assert win.history_list.count() == 0
    finally:
        win.close()
        backend.shutdown()
