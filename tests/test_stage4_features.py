"""Тесты функций Этапа 4: внешние .mka аудиодорожки, сеть/VPN, full download, HDR, миниатюры и ассоциации Windows."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import libtorrent as lt

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.state_store import StateStore
from backend.torrent_manager import (
    TorrentManager,
    build_network_settings,
    match_external_audio_for_video,
)
from desktop.mpv_controller import MpvController
from desktop.start_view import find_local_external_audio
from desktop.thumbnail_service import is_time_in_downloaded_ranges
from desktop.win_associations import (
    PROG_ID,
    get_launch_command,
    register_file_associations,
    unregister_file_associations,
)


def test_match_external_audio_for_video() -> None:
    audio = [
        {"stem": "Anime Title - 05", "name": "Anime Title - 05.mka", "file_index": 10},
        {"stem": "Anime Title - 06", "name": "Anime Title - 06.mka", "file_index": 11},
        {"stem": "show s01 e02.rus", "name": "show s01 e02.rus.mka", "file_index": 12},
    ]
    m1 = match_external_audio_for_video("[SubGroup] Anime Title - 05 [1080p]", audio, total_videos=12)
    assert [x["name"] for x in m1] == ["Anime Title - 05.mka"]

    m2 = match_external_audio_for_video("show.s01e02.1080p", audio, total_videos=12)
    assert [x["name"] for x in m2] == ["show s01 e02.rus.mka"]


def test_find_local_external_audio_in_sibling_folders(tmp_path: Path) -> None:
    video = tmp_path / "Show.S01E02.1080p.mkv"
    video.write_bytes(b"v")

    same_dir = tmp_path / "Show.S01E02.1080p.mka"
    same_dir.write_bytes(b"a1")

    rus_dir = tmp_path / "Rus Sound" / "AniLibria"
    rus_dir.mkdir(parents=True)
    ep2_audio = rus_dir / "Show S01 E02.mka"
    ep2_audio.write_bytes(b"a2")
    ep3_audio = rus_dir / "Show S01 E03.mka"
    ep3_audio.write_bytes(b"a3")

    found = find_local_external_audio(video)
    found_paths = {p for p, _lbl in found}
    assert same_dir.resolve() in found_paths
    assert ep2_audio.resolve() in found_paths
    assert ep3_audio.resolve() not in found_paths


def test_build_network_settings_and_state_store(tmp_path: Path) -> None:
    s_default = build_network_settings(interface="", listen_port=6881, encryption_mode="enabled")
    assert s_default["listen_interfaces"] == "0.0.0.0:6881,[::]:6881"
    assert s_default["outgoing_interfaces"] == ""
    assert s_default["in_enc_policy"] == lt.enc_policy.pe_enabled
    assert s_default["allowed_enc_level"] == lt.enc_level.pe_both

    s_vpn = build_network_settings(interface="10.8.0.2", listen_port=51413, encryption_mode="forced")
    assert s_vpn["listen_interfaces"] == "10.8.0.2:51413"
    assert s_vpn["outgoing_interfaces"] == "10.8.0.2"
    assert s_vpn["in_enc_policy"] == lt.enc_policy.pe_forced
    assert s_vpn["out_enc_policy"] == lt.enc_policy.pe_forced
    assert s_vpn["allowed_enc_level"] == lt.enc_level.pe_rc4

    s_off = build_network_settings(interface="", listen_port=7000, encryption_mode="disabled")
    assert s_off["in_enc_policy"] == lt.enc_policy.pe_disabled
    assert s_off["allowed_enc_level"] == lt.enc_level.pe_plaintext

    store = StateStore(tmp_path, data_dir=tmp_path / "data", download_dir=tmp_path / "dl")
    updated = store.update_settings(
        network_interface="tun0",
        listen_port=55555,
        encryption_mode="forced",
        hdr_enabled=True,
    )
    assert updated["network_interface"] == "tun0"
    assert updated["listen_port"] == 55555
    assert updated["encryption_mode"] == "forced"
    assert updated["hdr_enabled"] is True


def test_full_download_files_keep_background_priority() -> None:
    piece_prios: dict[int, int] = {}
    file_prios: dict[int, int] = {0: 1, 1: 0}

    class _FakeFiles:
        def num_files(self) -> int:
            return 2

        def file_size(self, idx: int) -> int:
            return 4096

    class _FakeTI:
        def piece_length(self) -> int:
            return 1024

        def num_pieces(self) -> int:
            return 8

        def files(self) -> _FakeFiles:
            return _FakeFiles()

        def map_file(self, file_index: int, offset: int, _len: int):
            base = file_index * 4
            return SimpleNamespace(piece=base + (offset // 1024))

    class _FakeHandle:
        def is_valid(self) -> bool:
            return True

        def have_piece(self, _p: int) -> bool:
            return False

        def file_priority(self, fi: int, val: int | None = None) -> int:
            if val is not None:
                file_prios[fi] = val
            return file_prios.get(fi, 0)

        def piece_priority(self, p: int, val: int) -> None:
            piece_prios[p] = val

        def set_piece_deadline(self, _p: int, _ms: int) -> None:
            pass

        def reset_piece_deadline(self, _p: int) -> None:
            pass

        def clear_piece_deadlines(self) -> None:
            pass

    fake_tm = SimpleNamespace(
        _handle=_FakeHandle(),
        _torrent_info=_FakeTI(),
        _active_episode_index=0,
        _active_file_index=0,
        _active_first_piece=0,
        _active_last_piece=3,
        _head_end_piece=0,
        _tail_start_piece=3,
        _cursor_piece=0,
        _episodes=[{"index": 0, "file_index": 0}, {"index": 1, "file_index": 1}],
        _open_pieces={},
        _deadline_pieces=set(),
        _pinned_pieces={},
        _full_download_files=set(),
        _prefetch_active_episode_index=None,
        _sync_upload_limit=lambda _x: None,
    )
    fake_tm._apply_sliding_window = lambda start_p, force_clear=False: TorrentManager._apply_sliding_window(
        fake_tm, start_p, force_clear=force_clear  # type: ignore[arg-type]
    )

    selected = TorrentManager.set_full_download_files(fake_tm, [1])  # type: ignore[arg-type]
    assert selected == [1]
    assert file_prios[1] == 1
    # Куски 4..7 второго файла должны получить фоновый приоритет 1 (а не 0)
    for p in (4, 5, 6, 7):
        assert piece_prios.get(p) == 1


def test_mpv_hdr_flags_and_fallback() -> None:
    calls: list[list[str]] = []

    class _FakeProc:
        returncode = 1

        def poll(self) -> int:
            return 1

    def _fake_popen(args, **_kwargs):
        calls.append(list(args))
        return _FakeProc()

    ctrl = MpvController()
    with (
        patch("desktop.mpv_controller.find_mpv_executable", return_value=Path("mpv.exe")),
        patch("desktop.mpv_controller.find_osc_script", return_value=Path("mpv_osc.lua")),
        patch("desktop.mpv_controller.subprocess.Popen", side_effect=_fake_popen),
    ):
        try:
            ctrl.start(hwnd=12345, native_osc=True, hdr_enabled=True)
        except RuntimeError:
            pass

    # Первый запуск должен быть с --vo=gpu-next и --target-colorspace-hint=yes, второй — fallback на --vo=gpu
    assert len(calls) == 2
    assert "--vo=gpu-next" in calls[0]
    assert "--target-colorspace-hint=yes" in calls[0]
    assert "--vo=gpu" in calls[1]


def test_thumbnail_range_guard() -> None:
    assert is_time_in_downloaded_ranges(50.0, 100.0, None, is_local=True) is True
    assert is_time_in_downloaded_ranges(20.0, 100.0, [[0.0, 0.3], [0.8, 1.0]], is_local=False) is True
    assert is_time_in_downloaded_ranges(50.0, 100.0, [[0.0, 0.3], [0.8, 1.0]], is_local=False) is False
    assert is_time_in_downloaded_ranges(50.0, 0.0, [[0.0, 1.0]], is_local=True) is False


def test_win_associations_with_mocked_winreg() -> None:
    registry: dict[str, dict[str, str]] = {}

    class _FakeKey:
        def __init__(self, path: str) -> None:
            self.path = path
            registry.setdefault(path, {})

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    fake_winreg = types.SimpleNamespace(
        HKEY_CURRENT_USER=1,
        REG_SZ=1,
        KEY_READ=1,
        KEY_WRITE=2,
        CreateKey=lambda _root, sub: _FakeKey(sub),
        OpenKey=lambda _root, sub, _res=0, _acc=0: _FakeKey(sub) if sub in registry else (_ for _ in ()).throw(OSError("not found")),
        SetValueEx=lambda key, name, _res, _typ, val: registry[key.path].__setitem__(name, val),
        QueryValueEx=lambda key, name: (registry[key.path][name], 1) if name in registry.get(key.path, {}) else (_ for _ in ()).throw(OSError("no val")),
        EnumKey=lambda key, idx: (
            sorted({p[len(key.path) + 1 :].split("\\", 1)[0] for p in registry if p.startswith(key.path + "\\")})[idx]
            if idx < len({p[len(key.path) + 1 :].split("\\", 1)[0] for p in registry if p.startswith(key.path + "\\")})
            else (_ for _ in ()).throw(OSError("no more"))
        ),
        DeleteKey=lambda _root, sub: registry.pop(sub, None),
    )

    cmd = get_launch_command()
    assert "%1" in cmd

    with patch.dict(sys.modules, {"winreg": fake_winreg}), patch("desktop.win_associations._notify_shell"):
        register_file_associations(launch_cmd='"C:\\PlayTorr.exe" "%1"', reg_root=1)
        assert registry[r"Software\Classes\.torrent"][""] == PROG_ID
        assert registry[r"Software\Classes\magnet\shell\open\command"][""] == '"C:\\PlayTorr.exe" "%1"'
        unregister_file_associations(reg_root=1)
        assert r"Software\Classes\.torrent" not in registry
        assert rf"Software\Classes\{PROG_ID}" not in registry
        assert r"Software\Classes\magnet\shell\open\command" not in registry
