"""Тесты исправлений воспроизведения: ложный EOF, --no-config и битовая карта pieces."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.torrent_manager import TorrentManager
from desktop.mpv_controller import MpvController
from desktop.ui_main import MainWindow


def test_on_eof_does_not_mark_completed_on_early_disconnect() -> None:
    saved_calls: list[bool | None] = []
    countdown_started = False
    buffer_texts: list[str] = []
    osd_texts: list[str] = []

    fake_self = SimpleNamespace(
        _pending_resume_sec=10.0,
        _episode_completed=False,
        _active_episode_index=0,
        _episodes=[{"index": 0}, {"index": 1}],
        mpv=SimpleNamespace(position=120.0, duration=1400.0),
        _save_progress=lambda force_completed=None: saved_calls.append(force_completed),
        _start_next_ep_countdown=lambda: None,
        _set_buffer_text=lambda txt: buffer_texts.append(txt),
        _show_osd=lambda txt, duration_ms=1200: osd_texts.append(txt),
    )

    def _start_cd() -> None:
        nonlocal countdown_started
        countdown_started = True

    fake_self._start_next_ep_countdown = _start_cd

    MainWindow._on_eof(fake_self)  # type: ignore[arg-type]
    assert fake_self._episode_completed is False
    assert saved_calls == [False]
    assert countdown_started is False
    assert buffer_texts and osd_texts


def test_on_eof_marks_completed_at_end_of_video() -> None:
    saved_calls: list[bool | None] = []
    countdown_started = False

    fake_self = SimpleNamespace(
        _pending_resume_sec=10.0,
        _episode_completed=False,
        _active_episode_index=0,
        _episodes=[{"index": 0}, {"index": 1}],
        mpv=SimpleNamespace(position=1395.0, duration=1400.0),
        _save_progress=lambda force_completed=None: saved_calls.append(force_completed),
        _start_next_ep_countdown=lambda: None,
        _set_buffer_text=lambda _txt: None,
        _show_osd=lambda _txt, duration_ms=1200: None,
    )

    def _start_cd() -> None:
        nonlocal countdown_started
        countdown_started = True

    fake_self._start_next_ep_countdown = _start_cd

    MainWindow._on_eof(fake_self)  # type: ignore[arg-type]
    assert fake_self._episode_completed is True
    assert saved_calls == [True]
    assert countdown_started is True


def test_mpv_start_includes_no_config_flag() -> None:
    captured_args: list[str] = []

    class _FakeProc:
        returncode = 1

        def poll(self) -> int:
            return 1

    def _fake_popen(args, **_kwargs):
        captured_args.extend(args)
        return _FakeProc()

    ctrl = MpvController()
    with (
        patch("desktop.mpv_controller.find_mpv_executable", return_value=Path("mpv.exe")),
        patch("desktop.mpv_controller.find_osc_script", return_value=Path("mpv_osc.lua")),
        patch("desktop.mpv_controller.subprocess.Popen", side_effect=_fake_popen),
    ):
        try:
            ctrl.start(hwnd=12345, native_osc=True)
        except RuntimeError:
            # Ожидаемый выход из-за _FakeProc.poll() == 1
            pass

    assert "--no-config" in captured_args


def test_compute_downloaded_ranges_uses_pieces_bitfield() -> None:
    class _ForbiddenHandle:
        def have_piece(self, _p: int) -> bool:
            raise AssertionError("have_piece() не должен вызываться при наличии битовой карты pieces")

    fake_tm = SimpleNamespace(
        _handle=_ForbiddenHandle(),
        _torrent_info=object(),
        _active_file_index=0,
        _active_first_piece=2,
        _active_last_piece=5,
    )
    # Индексы 2..5 (всего 4 куска): [True, True, False, True]
    pieces = [False, False, True, True, False, True]
    ranges = TorrentManager._compute_downloaded_ranges(fake_tm, pieces=pieces)  # type: ignore[arg-type]
    assert ranges == [[0.0, 0.5], [0.75, 1.0]]
