"""Тесты Этапа 5: информативная история, статусы, порог фильтров и нижняя строка состояния."""

from __future__ import annotations

import json
import time
from pathlib import Path

from PySide6.QtWidgets import QApplication

from app import EmbeddedBackendServer
from backend.state_store import StateStore
from desktop.history_panel import build_history_entries, build_history_status
from desktop.start_view import (
    format_footer_cache_text,
    format_footer_network_text,
    format_remaining_time,
)
from desktop.ui_main import MainWindow


def test_format_remaining_time() -> None:
    assert format_remaining_time(0, None) == ""
    assert format_remaining_time(0, 0) == ""
    assert format_remaining_time(570, 600) == "осталось < 1 мин"
    assert format_remaining_time(17 * 60, 48 * 60) == "осталось 31 мин"
    assert format_remaining_time(0, 3600) == "осталось 1 ч"
    assert format_remaining_time(0, 90 * 60) == "осталось 1 ч 30 мин"


def test_format_footer_cache_and_network_text() -> None:
    gb = 1024 ** 3
    assert format_footer_cache_text(None, 0, 50 * gb) == "Кэш: … · свободно 50.0 ГБ"
    assert format_footer_cache_text(None, 20, 50 * gb) == "Кэш: … из 20 ГБ · свободно 50.0 ГБ"
    assert format_footer_cache_text(0, 20, 50 * gb) == "Кэш: 0 из 20 ГБ · свободно 50.0 ГБ"
    assert format_footer_cache_text(14 * gb, 20, 50 * gb) == "Кэш: 14.0 из 20 ГБ · свободно 50.0 ГБ"
    assert format_footer_cache_text(14 * gb, 0, 50 * gb) == "Кэш: 14.0 ГБ · свободно 50.0 ГБ"
    assert format_footer_cache_text(500 * 1024 * 1024, 20, None) == "Кэш: 500 МБ из 20 ГБ"
    assert format_footer_cache_text(14 * gb, 0, None) == "Кэш: 14.0 ГБ"

    t_off = format_footer_network_text(False, "")
    assert t_off == "Раздача выкл · Интерфейс: авто"
    assert "vpn" not in t_off.lower()

    t_on = format_footer_network_text(True, "tun0")
    assert t_on == "Раздача вкл · Интерфейс: tun0"
    assert "vpn" not in t_on.lower()


def test_state_store_episode_progress_and_legacy_compat(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    dl_dir = tmp_path / "dl"
    data_dir.mkdir()
    dl_dir.mkdir()
    ih = "a" * 40

    # Старый state.json без episode_progress и episodes_count
    legacy_state = {
        "settings": {"download_dir": str(dl_dir)},
        "history": {
            ih: {
                "info_hash": ih,
                "name": "Old.Show",
                "episode_file_index": 0,
                "episode_name": "Old.Show.S01E01.mkv",
                "position_sec": 120.0,
                "duration_sec": 1200.0,
                "magnet_or_source": f"magnet:?xt=urn:btih:{ih}",
                "source_kind": "magnet",
                "updated_at": 100.0,
            }
        },
        "managed_downloads": [],
        "managed_torrents": {},
    }
    (data_dir / "state.json").write_text(json.dumps(legacy_state), encoding="utf-8")

    store = StateStore(project_root=tmp_path, data_dir=data_dir, download_dir=dl_dir)
    old_entry = store.get_progress(ih)
    assert old_entry is not None
    assert "episode_progress" not in old_entry
    assert "episodes_count" not in old_entry

    # Сохраняем прогресс для серии 0 с долей скачанного и общим числом серий
    store.update_progress(
        ih,
        "Old.Show",
        episode_file_index=0,
        episode_name="Old.Show.S01E01.mkv",
        position_sec=300.0,
        duration_sec=1200.0,
        episode_progress=0.4,
        episodes_count=10,
    )
    ep0 = store.get_episode_progress(ih, 0)
    assert ep0 is not None and ep0["episode_progress"] == 0.4
    assert store.get_progress(ih)["episodes_count"] == 10

    # Переключаемся на серию 1 без передачи episode_progress — доля от серии 0 не должна залипнуть
    store.update_progress(
        ih,
        "Old.Show",
        episode_file_index=1,
        episode_name="Old.Show.S01E02.mkv",
        position_sec=50.0,
        duration_sec=1200.0,
    )
    cur = store.get_progress(ih)
    assert cur is not None
    assert cur.get("episode_progress") is None
    assert store.get_episode_progress(ih, 0)["episode_progress"] == 0.4
    assert store.get_episode_progress(ih, 1).get("episode_progress") is None

    # Передаём долю скачанного для серии 1 с ограничением диапазона
    store.update_progress(
        ih,
        "Old.Show",
        episode_file_index=1,
        episode_progress=1.5,
    )
    assert store.get_progress(ih)["episode_progress"] == 1.0
    assert store.get_episode_progress(ih, 1)["episode_progress"] == 1.0


def test_build_history_status_and_subtitle(tmp_path: Path) -> None:
    gb = 1024 ** 3
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    managed_file = dl_dir / "ep.mkv"
    managed_file.write_bytes(b"\x00" * 16)
    local_file = tmp_path / "local.mkv"
    local_file.write_bytes(b"\x00" * 16)

    ih_full = "1" * 40
    ih_part = "2" * 40
    ih_miss = "3" * 40
    ih_old = "4" * 40

    # Чистые проверки build_history_status
    assert build_history_status("local", {}, False, 0) == ("Ваш файл", "local")
    assert build_history_status(
        "magnet",
        {"managed_path": str(managed_file), "episode_progress": 1.0},
        has_managed_on_disk=True,
        disk_size_bytes=14 * gb,
    ) == ("✓ На диске · 14.0 ГБ", "on_disk")
    # Даже при размере папки 14 ГБ, если текущая серия скачана на 40% — не пишем «На диске»
    assert build_history_status(
        "magnet",
        {"managed_path": str(managed_file), "episode_progress": 0.4},
        has_managed_on_disk=True,
        disk_size_bytes=14 * gb,
    ) == ("Скачано 40%", "partial")
    # Если данных о серии нет (старый state.json) — статус скрываем даже при ненулевом размере папки
    assert build_history_status(
        "magnet",
        {"managed_path": str(managed_file)},
        has_managed_on_disk=True,
        disk_size_bytes=14 * gb,
    ) == ("", "")
    # Если managed_path удалён с диска или очищен — «Нет на диске»
    assert build_history_status(
        "magnet",
        {"managed_path": str(tmp_path / "gone.mkv")},
        has_managed_on_disk=False,
        disk_size_bytes=0,
    ) == ("Нет на диске", "missing")
    assert build_history_status(
        "magnet",
        {"managed_path": None},
        has_managed_on_disk=False,
        disk_size_bytes=0,
    ) == ("Нет на диске", "missing")
    # Старая запись без managed_path и episode_progress — статус пустой
    assert build_history_status(
        "magnet",
        {},
        has_managed_on_disk=False,
        disk_size_bytes=0,
    ) == ("", "")

    items = [
        {
            "info_hash": ih_full,
            "name": "Show.1080p",
            "episode_file_index": 4,
            "episode_name": "Show.S02E05.1080p.WEB-DL.mkv",
            "position_sec": 17 * 60,
            "duration_sec": 48 * 60,
            "magnet_or_source": f"magnet:?xt=urn:btih:{ih_full}",
            "source_kind": "magnet",
            "managed_path": str(managed_file),
            "episode_progress": 1.0,
            "episodes_count": 10,
            "updated_at": 400.0,
        },
        {
            "info_hash": ih_part,
            "name": "PartShow",
            "episode_file_index": 0,
            "episode_name": "PartShow.S01E01.mkv",
            "position_sec": 60.0,
            "duration_sec": 600.0,
            "magnet_or_source": f"magnet:?xt=urn:btih:{ih_part}",
            "source_kind": "magnet",
            "managed_path": str(managed_file),
            "episode_progress": 0.4,
            "updated_at": 300.0,
        },
        {
            "info_hash": ih_miss,
            "name": "MissShow",
            "magnet_or_source": f"magnet:?xt=urn:btih:{ih_miss}",
            "source_kind": "magnet",
            "managed_path": str(tmp_path / "missing_dir"),
            "updated_at": 200.0,
        },
        {
            "info_hash": ih_old,
            "name": "LegacyShow",
            "magnet_or_source": f"magnet:?xt=urn:btih:{ih_old}",
            "source_kind": "magnet",
            "updated_at": 100.0,
        },
        {
            "info_hash": "local:1",
            "name": "My.Local.Movie.2020.mkv",
            "magnet_or_source": str(local_file),
            "source_kind": "local",
            "position_sec": 60.0,
            "duration_sec": 600.0,
            "updated_at": 50.0,
        },
    ]

    entries = build_history_entries(
        items,
        resolve_torrent_copy=lambda _it: None,
        get_disk_size=lambda _p: 14 * gb,
    )
    by_hash = {e["item"]["info_hash"]: e for e in entries}

    assert by_hash[ih_full]["subtitle"] == "Сезон 2 · серия 5 из 10 · осталось 31 мин"
    assert by_hash[ih_full]["status_text"] == "✓ На диске · 14.0 ГБ"
    assert by_hash[ih_full]["status_kind"] == "on_disk"

    assert by_hash[ih_part]["status_text"] == "Скачано 40%"
    assert by_hash[ih_part]["status_kind"] == "partial"

    assert by_hash[ih_miss]["status_text"] == "Нет на диске"
    assert by_hash[ih_miss]["status_kind"] == "missing"

    assert by_hash[ih_old]["status_text"] == ""
    assert by_hash[ih_old]["status_kind"] == ""

    assert by_hash["local:1"]["status_text"] == "Ваш файл"
    assert by_hash["local:1"]["status_kind"] == "local"


def test_filter_threshold_and_footer_bg_signal(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    backend = EmbeddedBackendServer(port=0, data_dir=tmp_path / "data", download_dir=tmp_path / "dl")
    backend.start()
    backend.store.update_settings(cache_quota_gb=20, seeding_enabled=True, network_interface="wg0")
    win = MainWindow(backend)
    win._mpv_started = True
    try:
        # 9 записей -> фильтр скрыт
        now = time.time()
        for idx in range(9):
            ih = f"{idx + 1:040d}"
            backend.store.update_progress(
                ih,
                f"Show{idx}",
                position_sec=30.0,
                duration_sec=600.0,
                magnet_or_source=f"magnet:?xt=urn:btih:{ih}",
                source_kind="magnet",
            )
            backend.store._state["history"][ih]["updated_at"] = now + idx
        win._refresh_history()
        app.processEvents()
        assert win.history_filter_bar.isHidden()

        # Активный фильтр при 9 записях -> панель фильтров видна
        win._on_history_filter_chip("torrents", True)
        app.processEvents()
        assert not win.history_filter_bar.isHidden()
        win._on_history_filter_chip("all", True)
        app.processEvents()
        assert win.history_filter_bar.isHidden()

        # 10-я запись -> панель фильтров видна без активного фильтра
        ih10 = f"{10:040d}"
        backend.store.update_progress(
            ih10,
            "Show10",
            position_sec=30.0,
            duration_sec=600.0,
            magnet_or_source=f"magnet:?xt=urn:btih:{ih10}",
            source_kind="magnet",
        )
        win._refresh_history()
        app.processEvents()
        assert not win.history_filter_bar.isHidden()

        # Фоновый сигнал размера кэша > 2 ГБ
        big_size = 14 * (1024 ** 3)
        win.footerCacheSizeReady.emit(win._footer_cache_req_id, big_size)
        app.processEvents()
        assert win._footer_cache_bytes == big_size
        assert "Кэш: 14.0 из 20 ГБ" in win.lbl_footer_cache.text()
        assert "свободно" in win.lbl_footer_cache.text()
        assert win.lbl_footer_net.text() == "Раздача вкл · Интерфейс: wg0"
        assert str(backend.store.get_download_dir()) in win.btn_open_dl.toolTip()
    finally:
        win.close()
        backend.shutdown()
