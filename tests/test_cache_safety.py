"""Тесты безопасности очистки кэша и дисковой квоты."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import (
    clear_managed_cache,
    delete_managed_torrent,
    enforce_cache_quota,
    get_managed_cache_size,
)
from backend.state_store import StateStore


def _make_file(path: Path, size_bytes: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size_bytes)
    return path


def test_delete_managed_torrent_keeps_user_files_and_removes_empty_dirs(tmp_path: Path) -> None:
    dl_dir = tmp_path / "downloads"
    store = StateStore(tmp_path, data_dir=tmp_path / "data", download_dir=dl_dir)

    shared_folder = dl_dir / "Season1"
    torrent_ep = _make_file(shared_folder / "ep1.mkv", 1024)
    torrent_sub = _make_file(shared_folder / "subs" / "ep1.ass", 128)
    user_file = _make_file(shared_folder / "my_notes.txt", 512)

    store.register_managed_download(
        shared_folder,
        info_hash="t1",
        files=[torrent_ep, torrent_sub],
        save_path=dl_dir,
    )

    # Размер кэша должен считать только файлы раздачи, без my_notes.txt
    assert get_managed_cache_size(store) == 1024 + 128

    freed = delete_managed_torrent(store, "t1")
    assert freed == 1024 + 128
    assert not torrent_ep.exists()
    assert not torrent_sub.exists()
    # Пустая подпапка subs удалена
    assert not (shared_folder / "subs").exists()
    # Чужой файл пользователя и папка с ним сохранены
    assert user_file.exists()
    assert shared_folder.exists()


def test_clear_managed_cache_preserves_user_files(tmp_path: Path) -> None:
    dl_dir = tmp_path / "downloads"
    resume_dir = tmp_path / "data" / "resume"
    resume_dir.mkdir(parents=True, exist_ok=True)
    store = StateStore(tmp_path, data_dir=tmp_path / "data", download_dir=dl_dir)

    # Раздача 1 в общей папке с чужим файлом
    shared = dl_dir / "Show"
    ep = _make_file(shared / "show.s01e01.mkv", 2048)
    user_file = _make_file(shared / "personal.txt", 256)
    store.register_managed_download(shared, info_hash="ih_shared", files=[ep], save_path=dl_dir)

    # Раздача 2 в отдельной папке без чужих файлов
    solo = dl_dir / "SoloShow"
    solo_ep = _make_file(solo / "solo.mkv", 1024)
    store.register_managed_download(solo, info_hash="ih_solo", files=[solo_ep], save_path=dl_dir)

    cleared_resume = False

    def _clear_resume() -> None:
        nonlocal cleared_resume
        cleared_resume = True

    fake_tm = SimpleNamespace(resume_dir=resume_dir, clear_resume_data=_clear_resume)
    freed = clear_managed_cache(store, fake_tm)  # type: ignore[arg-type]

    assert freed == 2048 + 1024
    assert not ep.exists()
    assert not solo_ep.exists()
    assert not solo.exists()  # пустая папка удалена
    assert user_file.exists()  # чужой файл цел
    assert cleared_resume


def test_quota_protects_active_torrent_even_without_history(tmp_path: Path) -> None:
    dl_dir = tmp_path / "downloads"
    store = StateStore(tmp_path, data_dir=tmp_path / "data", download_dir=dl_dir)

    active_file = _make_file(dl_dir / "Active" / "ep1.mkv", 1000)
    old_file = _make_file(dl_dir / "Old" / "ep1.mkv", 1000)

    # Активная раздача зарегистрирована, но записи в history ещё нет
    store.register_managed_download(dl_dir / "Active", info_hash="active_ih", files=[active_file], save_path=dl_dir)
    store.register_managed_download(dl_dir / "Old", info_hash="old_ih", files=[old_file], save_path=dl_dir)
    store.update_progress("old_ih", name="Old Show", position_sec=10.0)

    # Квота = 1000 байт: должна удалиться старая раздача, а активная — остаться
    freed = enforce_cache_quota(store, active_info_hash="active_ih", quota_bytes_override=1000)
    assert freed == 1000
    assert not old_file.exists()
    assert active_file.exists()


def test_quota_cleans_torrents_in_previous_download_dir(tmp_path: Path) -> None:
    dl1 = tmp_path / "dl1"
    dl2 = tmp_path / "dl2"
    dl1.mkdir()
    dl2.mkdir()
    store = StateStore(tmp_path, data_dir=tmp_path / "data", download_dir=dl1)

    old_file = _make_file(dl1 / "OldShow" / "ep1.mkv", 2000)
    store.register_managed_download(dl1 / "OldShow", info_hash="old_dir_ih", files=[old_file], save_path=dl1)
    store.update_progress("old_dir_ih", name="OldShow", position_sec=5.0)

    # Пользователь сменил папку загрузок
    store.update_settings(download_dir=str(dl2))
    new_file = _make_file(dl2 / "NewShow" / "ep1.mkv", 2000)
    store.register_managed_download(dl2 / "NewShow", info_hash="new_dir_ih", files=[new_file], save_path=dl2)
    store.update_progress("new_dir_ih", name="NewShow", position_sec=5.0)

    freed = enforce_cache_quota(store, active_info_hash="new_dir_ih", quota_bytes_override=2000)
    assert freed == 2000
    assert not old_file.exists()
    assert new_file.exists()
