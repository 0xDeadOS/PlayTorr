"""Тесты хранилища StateStore: защита истории, .bak, managed_path, лимит 100 и known_download_dirs."""

from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.state_store import StateStore


def test_load_preserves_history_when_download_dir_unavailable(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    dl_dir = tmp_path / "downloads"
    data_dir.mkdir()
    dl_dir.mkdir()

    # Создаём файл-блокиратор, чтобы Path(blocker / "subdir").mkdir() гарантированно бросил OSError
    blocker = tmp_path / "blocked_drive"
    blocker.write_text("not a dir", encoding="utf-8")
    unavailable_dir = blocker / "downloads"

    state_file = data_dir / "state.json"
    initial = {
        "settings": {
            "download_dir": str(unavailable_dir),
            "volume": 77.0,
        },
        "history": {
            "abc123": {
                "info_hash": "abc123",
                "name": "Saved Show",
                "position_sec": 123.4,
                "duration_sec": 1400.0,
                "updated_at": 1000.0,
            }
        },
        "managed_downloads": [],
    }
    state_file.write_text(json.dumps(initial), encoding="utf-8")

    store = StateStore(tmp_path, data_dir=data_dir, download_dir=dl_dir)

    hist = store.get_history()
    assert len(hist) == 1
    assert hist[0]["info_hash"] == "abc123"
    assert hist[0]["name"] == "Saved Show"
    assert store.get_settings()["volume"] == 77.0
    # Настроенный путь не должен затираться в state.json при временной недоступности диска
    assert store.get_settings()["download_dir"] == str(unavailable_dir)
    # get_download_dir безопасно откатывается на default_download_dir
    assert store.get_download_dir() == dl_dir.resolve()

    # Сохранение новой настройки не стирает историю
    store.update_settings(volume=80.0)
    reloaded = json.loads(state_file.read_text(encoding="utf-8"))
    assert "abc123" in reloaded["history"]
    assert reloaded["settings"]["download_dir"] == str(unavailable_dir)


def test_corrupt_json_creates_bak_file(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    dl_dir = tmp_path / "downloads"
    data_dir.mkdir()
    state_file = data_dir / "state.json"
    corrupt_content = "{not valid json!!!"
    state_file.write_text(corrupt_content, encoding="utf-8")

    store = StateStore(tmp_path, data_dir=data_dir, download_dir=dl_dir)
    assert store.get_history() == []

    backups = list(data_dir.glob("state.json.*.bak"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == corrupt_content

    # Новый state.json валиден
    parsed = json.loads(state_file.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)


def test_managed_path_populated_when_registered_before_history(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    store = StateStore(tmp_path, data_dir=data_dir, download_dir=dl_dir)

    root = dl_dir / "MyShow"
    ep_file = root / "ep1.mkv"
    store.register_managed_download(
        root,
        info_hash="DeadBeef01",
        files=[ep_file],
        save_path=dl_dir,
    )
    assert store.get_progress("deadbeef01") is None

    # Первый вызов update_progress должен автоматически подтянуть managed_path
    entry = store.update_progress(
        "deadbeef01",
        name="MyShow",
        episode_file_index=0,
        position_sec=42.0,
        duration_sec=1400.0,
    )
    assert entry["managed_path"] == str(root.resolve())
    saved = store.get_progress("deadbeef01")
    assert saved is not None
    assert saved["managed_path"] == str(root.resolve())


def test_get_history_returns_more_than_25_entries(tmp_path: Path) -> None:
    store = StateStore(tmp_path, data_dir=tmp_path / "data", download_dir=tmp_path / "downloads")
    for i in range(40):
        store.update_progress(f"hash_{i:03d}", name=f"Show {i}", position_sec=10.0)

    all_items = store.get_history()
    assert len(all_items) == 40

    limited = store.get_history(limit=10)
    assert len(limited) == 10


def test_known_download_dirs_preserved_on_change(tmp_path: Path) -> None:
    dl1 = tmp_path / "dl1"
    dl2 = tmp_path / "dl2"
    dl1.mkdir()
    dl2.mkdir()
    store = StateStore(tmp_path, data_dir=tmp_path / "data", download_dir=dl1)
    store.update_settings(download_dir=str(dl2))

    roots = store.get_allowed_download_roots()
    assert dl1.resolve() in roots
    assert dl2.resolve() in roots
