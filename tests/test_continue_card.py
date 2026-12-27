"""Тесты карточки «Продолжить» (ContinueCard) и связанной логики истории."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from app import EmbeddedBackendServer
from backend.state_store import local_history_key
from desktop.history_panel import build_history_entries, is_series_entry, select_continue_entry
from desktop.start_view import format_relative_time
from desktop.ui_main import MainWindow


def test_format_relative_time() -> None:
    now = 1_700_000_000.0
    assert format_relative_time(None, now=now) == ""
    assert format_relative_time(0, now=now) == ""
    assert format_relative_time(now - 20, now=now) == "только что"
    assert format_relative_time(now - 5 * 60, now=now) == "5 мин назад"
    assert format_relative_time(now - 3 * 3600, now=now) == "3 ч назад"
    assert format_relative_time(now - 86400, now=now) == "вчера"
    assert format_relative_time(now - 2 * 86400, now=now) == "2 дня назад"
    assert format_relative_time(now - 5 * 86400, now=now) == "5 дней назад"
    assert format_relative_time(now - 21 * 86400, now=now) == "21 день назад"
    assert format_relative_time(now - 65 * 86400, now=now) == "2 мес. назад"
    assert format_relative_time(now - 400 * 86400, now=now) == "1 год назад"
    assert format_relative_time(now - 800 * 86400, now=now) == "2 года назад"


def test_select_continue_entry() -> None:
    assert select_continue_entry([]) is None

    done_only = [
        {"is_done": True, "item": {"info_hash": "a", "updated_at": 500.0}},
        {"is_done": True, "item": {"info_hash": "b", "updated_at": 900.0}},
    ]
    assert select_continue_entry(done_only) is None

    mixed = [
        {"is_done": True, "item": {"info_hash": "done_new", "updated_at": 999.0}},
        {"is_done": False, "item": {"info_hash": "wip_old", "updated_at": 100.0}},
        {"is_done": False, "item": {"info_hash": "wip_new", "updated_at": 300.0}},
    ]
    picked = select_continue_entry(mixed)
    assert picked is not None and picked["item"]["info_hash"] == "wip_new"


def test_is_series_entry() -> None:
    assert is_series_entry({"kind": "magnet", "season": 2, "episode": 5, "item": {}}) is True
    assert is_series_entry({"kind": "magnet", "season": None, "episode": None, "item": {"episodes": {"0": {}, "1": {}}}}) is True
    assert is_series_entry({"kind": "magnet", "season": None, "episode": None, "item": {"episodes": {"0": {}}}}) is False
    assert is_series_entry({"kind": "torrent_file", "season": None, "episode": None, "item": {"episodes_count": 10}}) is True
    assert is_series_entry({"kind": "torrent_file", "season": None, "episode": None, "item": {"episodes_count": 1}}) is False
    assert is_series_entry({"kind": "local", "grouped_local_folder": "C:/Shows/S1", "item": {}}) is True
    assert is_series_entry({"kind": "local", "grouped_local_folder": "", "item": {}}, local_folder_has_multiple=True) is True
    assert is_series_entry({"kind": "local", "grouped_local_folder": "", "item": {}}, local_folder_has_multiple=False) is False


def _make_window(tmp_path: Path) -> tuple[QApplication, EmbeddedBackendServer, MainWindow]:
    app = QApplication.instance() or QApplication([])
    backend = EmbeddedBackendServer(port=0, data_dir=tmp_path / "data", download_dir=tmp_path / "dl")
    backend.start()
    win = MainWindow(backend)
    win._mpv_started = True
    return app, backend, win


def test_continue_card_ui_magnet_dedupe_and_filters(tmp_path: Path) -> None:
    app, backend, win = _make_window(tmp_path)
    try:
        ih_series = "a" * 40
        ih_other = "b" * 40
        ih_done = "c" * 40
        now = time.time()

        backend.store.update_progress(
            ih_series,
            "My.Series.1080p",
            episode_file_index=4,
            episode_name="My.Series.S02E05.1080p.WEB-DL.mkv",
            position_sec=18 * 60 + 42,
            duration_sec=48 * 60 + 10,
            magnet_or_source=f"magnet:?xt=urn:btih:{ih_series}",
            source_kind="magnet",
        )
        backend.store._state["history"][ih_series]["updated_at"] = now - 7200

        backend.store.update_progress(
            ih_other,
            "Older.Movie.2020.1080p",
            position_sec=60.0,
            duration_sec=6000.0,
            magnet_or_source=f"magnet:?xt=urn:btih:{ih_other}",
            source_kind="magnet",
        )
        backend.store._state["history"][ih_other]["updated_at"] = now - 9000

        backend.store.update_progress(
            ih_done,
            "Finished.Movie.2019",
            position_sec=590.0,
            duration_sec=600.0,
            magnet_or_source=f"magnet:?xt=urn:btih:{ih_done}",
            source_kind="magnet",
            completed=True,
        )
        backend.store._state["history"][ih_done]["updated_at"] = now - 10

        win._refresh_history()
        app.processEvents()

        assert not win.continue_card.isHidden()
        assert win.continue_card.lbl_title.text() == "My Series"
        assert win.continue_card.lbl_episode.text() == "Сезон 2 · серия 5"
        assert win.continue_card.lbl_time.text() == "18:42 из 48:10"
        assert win.continue_card.lbl_ago.text() == "2 ч назад"
        assert win.continue_card.btn_continue.text() == "Продолжить с 18:42"
        assert not win.continue_card.btn_episodes.isHidden()

        # В «Недавнем» не должно быть дубликата записи из ContinueCard
        list_hashes = [
            win.history_list.item(i).data(Qt.ItemDataRole.UserRole)["info_hash"]
            for i in range(win.history_list.count())
        ]
        assert ih_series not in list_hashes
        assert list_hashes == [ih_other, ih_done]

        # Поиск и фильтр не влияют на ContinueCard
        win._on_history_filter_chip("local", True)
        win._on_history_filter_changed("несществующий_запрос")
        app.processEvents()
        assert not win.continue_card.isHidden()
        assert win.continue_card.lbl_title.text() == "My Series"

        # Клик «Продолжить» и «Все серии» для magnet
        calls: list[dict[str, Any]] = []
        win.open_magnet = lambda m, pref=None, force_picker=False, start_from_zero=False: calls.append(
            {"magnet": m, "pref": pref, "force_picker": force_picker, "start_from_zero": start_from_zero}
        )
        win.continue_card.btn_continue.click()
        assert len(calls) == 1
        assert calls[0]["pref"] == 4
        assert calls[0]["force_picker"] is False

        win.continue_card.btn_episodes.click()
        assert len(calls) == 2
        assert calls[1]["pref"] is None
        assert calls[1]["force_picker"] is True
    finally:
        win.close()
        backend.shutdown()


def test_continue_card_movie_torrent_and_local_folder(tmp_path: Path) -> None:
    app, backend, win = _make_window(tmp_path)
    try:
        # 1. Фильм (.torrent): кнопка «Все серии» скрыта, клик открывает сохранённую копию
        ih_movie = "d" * 40
        t_copy = backend.store.save_torrent_copy(ih_movie, b"d8:announce1:xe")
        backend.store.update_progress(
            ih_movie,
            "Inception.2010.1080p.BluRay",
            position_sec=300.0,
            duration_sec=8880.0,
            source_kind="torrent_file",
            torrent_file_path=str(t_copy),
        )
        win._refresh_history()
        assert not win.continue_card.isHidden()
        assert win.continue_card.btn_episodes.isHidden()

        t_calls: list[dict[str, Any]] = []
        win.open_torrent_file = lambda p, preferred_file_index=None, force_picker=False, start_from_zero=False: t_calls.append(
            {"path": p, "pref": preferred_file_index, "force_picker": force_picker}
        )
        win.continue_card.btn_continue.click()
        assert len(t_calls) == 1
        assert t_calls[0]["path"] == t_copy
        assert t_calls[0]["force_picker"] is False

        # 2. Локальная папка с 2 сериями: кнопка «Все серии» видна и вызывает _pick_local_series_episode
        series_dir = tmp_path / "LocalShow"
        series_dir.mkdir()
        ep1 = series_dir / "LocalShow.S01E01.mkv"
        ep2 = series_dir / "LocalShow.S01E02.mkv"
        ep1.write_bytes(b"\x00" * 16)
        ep2.write_bytes(b"\x00" * 16)
        k_ep1 = local_history_key(ep1)
        backend.store.update_progress(
            k_ep1,
            ep1.name,
            position_sec=120.0,
            duration_sec=1200.0,
            magnet_or_source=str(ep1.resolve()),
            source_kind="local",
        )
        backend.store._state["history"][k_ep1]["updated_at"] = time.time() + 100
        win._refresh_history()
        assert not win.continue_card.isHidden()
        assert not win.continue_card.btn_episodes.isHidden()

        l_calls: list[Path] = []
        picked_folders: list[str] = []
        win.open_local_video = lambda p, start_from_zero=False: l_calls.append(p)
        win._pick_local_series_episode = lambda folder: picked_folders.append(folder)

        win.continue_card.btn_continue.click()
        assert l_calls == [ep1.resolve()]

        win.continue_card.btn_episodes.click()
        assert picked_folders == [str(series_dir.resolve())]
    finally:
        win.close()
        backend.shutdown()


def test_continue_card_hidden_when_only_done_or_active_session(tmp_path: Path) -> None:
    app, backend, win = _make_window(tmp_path)
    try:
        # Только завершённая запись -> карточка скрыта
        ih_done = "e" * 40
        backend.store.update_progress(
            ih_done,
            "Done.Only.2022",
            position_sec=600.0,
            duration_sec=600.0,
            magnet_or_source=f"magnet:?xt=urn:btih:{ih_done}",
            source_kind="magnet",
            completed=True,
        )
        win._refresh_history()
        assert win.continue_card.isHidden()
        assert not win.history_section.isHidden()
        assert win.history_list.count() == 1

        # Добавляем незавершённую запись -> карточка видна
        video = tmp_path / "active.mkv"
        video.write_bytes(b"\x00" * 16)
        k_vid = local_history_key(video)
        backend.store.update_progress(
            k_vid,
            video.name,
            position_sec=45.0,
            duration_sec=600.0,
            magnet_or_source=str(video.resolve()),
            source_kind="local",
        )
        win._refresh_history()
        assert not win.continue_card.isHidden()

        # Активная локальная сессия -> виден баннер активной сессии, ContinueCard скрыта
        win._source_kind = "local"
        win._local_path = video.resolve()
        win._mode = "start"
        win._refresh_active_session_banner()
        win._refresh_history()
        assert not win.active_session_card.isHidden()
        assert win.continue_card.isHidden()
    finally:
        win.close()
        backend.shutdown()
