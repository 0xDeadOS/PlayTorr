"""Тесты Этапа 6: пустое состояние, ожидание magnet и клавиша Enter на Главной."""

from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from app import EmbeddedBackendServer
from backend.state_store import local_history_key
from desktop.start_view import MAGNET_NO_PEERS_HINT_SEC, format_magnet_wait_state
from desktop.ui_main import MainWindow


def _make_window(tmp_path: Path) -> tuple[QApplication, EmbeddedBackendServer, MainWindow]:
    app = QApplication.instance() or QApplication([])
    backend = EmbeddedBackendServer(port=0, data_dir=tmp_path / "data", download_dir=tmp_path / "dl")
    backend.start()
    win = MainWindow(backend)
    win._mpv_started = True
    return app, backend, win


def test_format_magnet_wait_state() -> None:
    meta, hint = format_magnet_wait_state(0, 0, elapsed_sec=0.0, has_metadata=False)
    assert meta.startswith("Ищем пиров")
    assert hint == ""

    meta_wait, hint_wait = format_magnet_wait_state(
        0, 0, elapsed_sec=MAGNET_NO_PEERS_HINT_SEC, has_metadata=False
    )
    assert meta_wait.startswith("Ищем пиров")
    assert "ссылку" in hint_wait and "сети" in hint_wait and "интерфейс" in hint_wait

    meta_peers, hint_peers = format_magnet_wait_state(
        3, 1, elapsed_sec=MAGNET_NO_PEERS_HINT_SEC + 10.0, has_metadata=False
    )
    assert meta_peers.startswith("Получаем список файлов")
    assert hint_peers == ""

    meta_done, hint_done = format_magnet_wait_state(
        0, 0, elapsed_sec=MAGNET_NO_PEERS_HINT_SEC + 10.0, has_metadata=True
    )
    assert meta_done.startswith("Получаем список файлов")
    assert hint_done == ""


def test_empty_drop_zone_visibility(tmp_path: Path) -> None:
    app, backend, win = _make_window(tmp_path)
    try:
        win.show()
        app.processEvents()

        assert win.history_empty_card.objectName() == "emptyDropZone"
        assert win.lbl_empty_title.text() == "Перетащите сюда magnet, .torrent или видео"
        assert not win.history_empty_card.isHidden()
        assert win.history_section.isHidden()

        video = tmp_path / "Clip.S01E01.mkv"
        video.write_bytes(b"\x00" * 16)
        backend.store.update_progress(
            local_history_key(video),
            video.name,
            position_sec=30.0,
            duration_sec=300.0,
            magnet_or_source=str(video),
            source_kind="local",
        )
        win._refresh_history()
        app.processEvents()

        assert win.history_empty_card.isHidden()
        assert not win.continue_card.isHidden()
    finally:
        win.close()
        backend.shutdown()


def test_magnet_wait_card_transitions_and_cancel(tmp_path: Path) -> None:
    app, backend, win = _make_window(tmp_path)
    orig_get_status = backend.torrent.get_status
    orig_stop = win._stop_active_session
    stopped_calls: list[bool] = []
    status_state: dict = {
        "state": "metadata",
        "name": "Test Magnet",
        "num_peers": 0,
        "num_seeds": 0,
        "has_metadata": False,
        "error": None,
    }
    try:
        win.show()
        app.processEvents()
        backend.torrent.get_status = lambda: dict(status_state)
        win._stop_active_session = lambda save_progress=True: stopped_calls.append(save_progress)

        win._source_kind = "torrent"
        win._pending_magnet_pick = {
            "magnet": "magnet:?xt=urn:btih:" + "a" * 40,
            "info_hash": "a" * 40,
            "force_picker": False,
            "start_from_zero": False,
            "default_fi": None,
            "started_at": time.monotonic() - 5.0,
        }

        win._poll_torrent_status()
        assert not win.magnet_wait_card.isHidden()
        assert "Ищем пиров" in win.lbl_magnet_wait_meta.text()
        assert win.lbl_magnet_wait_hint.isHidden()
        assert not win.btn_cancel_magnet_wait.isHidden()

        # Через 30 секунд без метаданных и пиров появляется совет, поиск НЕ прерывается
        win._pending_magnet_pick["started_at"] = time.monotonic() - (MAGNET_NO_PEERS_HINT_SEC + 2.0)
        win._poll_torrent_status()
        assert "Ищем пиров" in win.lbl_magnet_wait_meta.text()
        assert not win.lbl_magnet_wait_hint.isHidden()
        assert "ссылку" in win.lbl_magnet_wait_hint.text()
        assert win._pending_magnet_pick is not None
        assert stopped_calls == []
        assert not win.btn_cancel_magnet_wait.isHidden()

        # При появлении пиров переходим к «Получаем список файлов», совет скрывается
        status_state["num_peers"] = 4
        status_state["num_seeds"] = 1
        win._poll_torrent_status()
        assert "Получаем список файлов" in win.lbl_magnet_wait_meta.text()
        assert win.lbl_magnet_wait_hint.isHidden()

        # Кнопка «Отмена» скрывает карточку и останавливает поиск
        win._cancel_pending_magnet_pick(stop_torrent=True)
        assert win.magnet_wait_card.isHidden()
        assert win.lbl_magnet_wait_hint.isHidden()
        assert win._pending_magnet_pick is None
        assert stopped_calls == [False]
    finally:
        backend.torrent.get_status = orig_get_status
        win._stop_active_session = orig_stop
        win.close()
        backend.shutdown()


def test_start_enter_continue_guards(tmp_path: Path) -> None:
    app, backend, win = _make_window(tmp_path)
    continue_calls: list[str] = []
    resume_calls: list[str] = []
    try:
        video = tmp_path / "Show.S01E02.mkv"
        video.write_bytes(b"\x00" * 16)
        backend.store.update_progress(
            local_history_key(video),
            video.name,
            position_sec=120.0,
            duration_sec=1200.0,
            magnet_or_source=str(video),
            source_kind="local",
        )
        win._on_continue_card_play = lambda: continue_calls.append("play")
        win._return_to_active_session = lambda: resume_calls.append("resume")
        win._refresh_history()
        win.show()
        app.processEvents()

        # 1. Фокус в поле ввода — Enter не должен запускать продолжение
        win.start_magnet_input.setFocus()
        app.processEvents()
        assert not win._can_start_enter_continue()
        win.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier))
        assert continue_calls == []

        # 2. Фокус в поиске по истории — Enter не должен запускать продолжение
        win.history_search_input.setFocus()
        app.processEvents()
        assert not win._can_start_enter_continue()

        # 3. Фокус в списке истории — Enter не должен запускать продолжение
        win.history_list.setFocus()
        app.processEvents()
        assert not win._can_start_enter_continue()

        # 4. Фокус на кнопке — Enter не должен запускать продолжение
        win.btn_start_go.setFocus()
        app.processEvents()
        assert not win._can_start_enter_continue()
        win.btn_open_dl.setFocus()
        app.processEvents()
        assert not win._can_start_enter_continue()

        # 5. Фокус вне полей/списка/кнопок, но поле ввода непустое — не запускаем
        win.continue_card.setFocus()
        win.start_magnet_input.setText("magnet:?xt=urn:btih:1234")
        app.processEvents()
        assert not win._can_start_enter_continue()

        # 6. Поле пустое и фокус нейтральный — Enter продолжает последнее
        win.start_magnet_input.clear()
        win.continue_card.setFocus()
        app.processEvents()
        assert win._can_start_enter_continue()
        win.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier))
        assert continue_calls == ["play"]

        # 7. Во время ожидания magnet — Enter не запускает продолжение
        win._pending_magnet_pick = {"started_at": time.monotonic()}
        assert not win._can_start_enter_continue()
        win._pending_magnet_pick = None

        # 8. При активной сессии Enter возвращает в активную сессию
        win._source_kind = "local"
        win._local_path = video
        win._refresh_active_session_banner()
        win.active_session_card.setFocus()
        app.processEvents()
        assert win._can_start_enter_continue()
        win.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Enter, Qt.KeyboardModifier.NoModifier))
        assert resume_calls == ["resume"]
    finally:
        win.close()
        app.processEvents()
        backend.shutdown()
