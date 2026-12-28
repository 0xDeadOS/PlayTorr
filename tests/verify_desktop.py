"""Проверки нативного приложения PlayTorr (.exe), smart_features, HEAD и Next-Episode Prefetch."""

from __future__ import annotations

import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import warnings
from pathlib import Path

import libtorrent as lt

warnings.filterwarnings("ignore", category=DeprecationWarning)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import EmbeddedBackendServer
from backend.mp4_index import parse_moov_bytes
from backend.smart_features import (
    UndoSeekStack,
    describe_track,
    match_track,
    norm_lang,
    skip_kind,
    step_speed,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_smart_features() -> None:
    print("[1/7] Проверка smart_features (главы, подбор дорожек, norm_lang, скорости, UndoSeek)...")
    assert norm_lang("und") is None, "Неопределённый язык 'und' должен нормализоваться в None"
    assert norm_lang("unk") is None
    assert norm_lang("rus") == "ru"
    assert norm_lang("jpn") == "ja"
    assert skip_kind("01. Opening") == "intro"
    assert skip_kind("Opening Theme") == "intro"
    assert skip_kind("Заставка") == "intro"
    assert skip_kind("Ending") == "credits"
    assert skip_kind("Эндинг") == "credits"
    assert skip_kind("Previously on Lost...") == "recap"
    assert skip_kind("Ending the war for good") is None, "Не должно быть ложного срабатывания по подстроке!"
    assert skip_kind("Субтитры") is None, "Слово 'Субтитры' не должно совпадать с 'титры'!"
    assert skip_kind("(unnamed)") is None
    assert skip_kind(None) is None

    ep1_audio = [
        {"id": 1, "lang": "jpn", "title": "Original", "codec": "flac", "forced": False},
        {"id": 2, "lang": "rus", "title": "Movie Dubbing", "codec": "eac3", "forced": False},
    ]
    wish = describe_track(ep1_audio[1], ep1_audio)
    ep2_audio = [
        {"id": 1, "lang": "eng", "title": "English", "codec": "eac3", "forced": False},
        {"id": 2, "lang": "jpn", "title": "Original", "codec": "flac", "forced": False},
        {"id": 3, "lang": "ru", "title": "Movie Dubbing", "codec": "eac3", "forced": False},
        {"id": 4, "lang": "rus", "title": "Forced Signs", "codec": "eac3", "forced": True},
    ]
    matched = match_track(ep2_audio, wish)
    assert matched is not None and matched["id"] == 3, f"Неверный подбор дорожки: {matched}"

    # forced=True не должен побеждать forced=False
    wish_forced = {"lang": "rus", "title": None, "codec": None, "forced": True, "index": 0}
    matched_f = match_track(ep2_audio, wish_forced)
    assert matched_f is not None and matched_f["id"] == 4, f"Неверный подбор forced-дорожки: {matched_f}"

    # При lang='und' подбор должен опираться на название (а не на +100 баллов за совпадение 'und')
    und_tracks = [
        {"id": 1, "lang": "und", "title": "Original Eng", "codec": "aac", "forced": False},
        {"id": 2, "lang": "und", "title": "DUB [LostFilm.tv]", "codec": "ac3", "forced": False},
    ]
    matched_und = match_track(und_tracks, {"lang": "und", "title": "LostFilm", "codec": None, "forced": False, "index": 0})
    assert matched_und is not None and matched_und["id"] == 2, f"Неверный подбор und-дорожки: {matched_und}"

    assert step_speed(1.0, 1) == 1.25
    assert step_speed(1.0, -1) == 0.75
    assert step_speed(4.0, 1) == 4.0

    undo = UndoSeekStack()
    undo.push("src1", 12.0)
    undo.push("src1", 120.0)
    assert undo.pop("src1") == 120.0
    assert undo.pop("src1") == 12.0
    assert undo.pop("src1") is None
    print("      OK")


def test_ui_geometry_and_icons() -> None:
    print("[2/7] Проверка векторных SVG-иконок, геометрии окна, диалогов и оптимизаций...")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QPushButton
    from desktop.dialogs import EpisodePickerDialog, SettingsDialog
    from desktop.icons import ICONS, svg_pixmap
    from desktop.ui_main import MainWindow

    app = QApplication.instance() or QApplication([])

    # Все SVG-иконки должны рендериться с непрозрачными пикселями
    for name in ICONS:
        pix = svg_pixmap(name, size=20, color="#eef2f7")
        assert not pix.isNull(), f"SVG-иконка '{name}' пустая"
        img = pix.toImage()
        has_ink = any(
            img.pixelColor(x, y).alpha() > 0
            for x in range(0, img.width(), 2)
            for y in range(0, img.height(), 2)
        )
        assert has_ink, f"SVG-иконка '{name}' полностью прозрачная"

    work_dir = Path(tempfile.mkdtemp(prefix="tvp_ui_"))
    backend = EmbeddedBackendServer(port=0, data_dir=work_dir / "data", download_dir=work_dir / "dl")
    backend.start()
    try:
        win = MainWindow(backend)
        win._mpv_started = True  # не запускаем mpv.exe в headless проверке вёрстки
        assert win._native_osc is True, "В проекте должен быть включён нативный OSC"
        win.resize(820, 500)
        win.show()
        win._enter_player_mode()
        app.processEvents()
        assert win.video_surface.width() > 0 and win.video_surface.height() > 0
        assert win.video_surface.width() <= win.width() and win.video_surface.height() <= win.height()

        # Проверяем отсутствие эмодзи на всех кнопках главного окна и диалогов
        settings_dlg = SettingsDialog(backend, win)
        picker_dlg = EpisodePickerDialog(
            "Test",
            [{"index": 0, "file_index": 0, "name": "E1.mkv", "rel_path": "E1.mkv", "size": 1024}],
            backend.store,
            parent=win,
        )
        emoji_chars = set("⏮⏸⏭🔊🔉🔇⚙⛶⏩✕←▶")
        for btn in (
            win.findChildren(QPushButton)
            + settings_dlg.findChildren(QPushButton)
            + picker_dlg.findChildren(QPushButton)
        ):
            txt = btn.text()
            bad = [ch for ch in txt if ch in emoji_chars]
            assert not bad, f"Найдены эмодзи {bad} в кнопке '{txt}'"
        settings_dlg.close()
        picker_dlg.close()

        # Проверяем отсутствие шторма _push_osc_state() на каждом тике позиции
        osc_calls: list[dict] = []
        orig_send_osc = win.mpv.send_osc_state
        win.mpv.send_osc_state = lambda payload: osc_calls.append(dict(payload))
        try:
            win._chapters = []
            win._osc_skip_label = ""
            win._osc_skip_to = 0.0
            win._osc_skip_idx = -1
            for t_sec in range(1, 11):
                win._on_position(float(t_sec))
            assert len(osc_calls) == 0, f"Не должно быть шторма _push_osc_state без смены skip: {len(osc_calls)}"
            win._chapters = [
                {"index": 0, "start": 0.0, "end": 90.0, "title": "Opening", "skip_type": "intro", "skip_label": "Пропустить заставку"}
            ]
            win._on_position(5.0)
            win._on_position(6.0)
            assert len(osc_calls) == 1, f"Ожидался ровно 1 вызов send_osc_state при входе в заставку, получено {len(osc_calls)}"
        finally:
            win.mpv.send_osc_state = orig_send_osc

        # Проверяем дебаунс сохранения громкости
        for v in (61.0, 62.0, 63.0, 64.0, 65.0):
            win._on_volume_changed(v, False)
        assert win._vol_save_timer.isActive(), "Таймер дебаунса громкости должен быть активен"
        win._flush_volume_settings()
        assert abs(float(backend.store.get_settings().get("volume", 0.0)) - 65.0) < 0.01

        # Проверяем сохранение выбранной дорожки по ID (без race condition с track-list)
        # и восстановление после fileLoaded новой серии
        chosen_audio_ids: list[int] = []
        orig_set_audio = win.mpv.set_audio
        win.mpv.set_audio = lambda aid: chosen_audio_ids.append(int(aid))
        try:
            win._source_key = "ih:0"
            win._file_loaded_for_key = "ih:0"
            win._audio_tracks = [
                {"id": 1, "lang": "eng", "title": "Original", "codec": "aac", "selected": True, "label": "1. ENG"},
                {"id": 2, "lang": "rus", "title": "LostFilm", "codec": "ac3", "selected": False, "label": "2. RUS"},
            ]
            # mpv ещё не прислал обновлённый selected, но OSC уже прислал id=2
            win._on_mpv_client_message(["tvp-action", "audio-changed", "2"])
            assert win._audio_wish and win._audio_wish.get("lang") == "rus", (
                f"Ожидалась русская дорожка по id=2, получено: {win._audio_wish}"
            )
            # Переключение на серию 1: track-list от старой серии не должен «съесть» восстановление
            win._source_key = "ih:1"
            win._file_loaded_for_key = ""
            win._audio_wish_applied_key = ""
            win._sub_wish_applied_key = ""
            win._on_tracks_changed(
                [
                    {"id": 1, "lang": "eng", "title": "Original", "codec": "aac", "selected": True, "label": "1. ENG"},
                    {"id": 2, "lang": "rus", "title": "LostFilm", "codec": "ac3", "selected": False, "label": "2. RUS"},
                ],
                [],
            )
            assert chosen_audio_ids == [], "Нельзя применять дорожку до fileLoaded новой серии"
            win._on_file_loaded()
            assert chosen_audio_ids == [2], f"После fileLoaded должна выбраться дорожка id=2, а не {chosen_audio_ids}"
        finally:
            win.mpv.set_audio = orig_set_audio

        # Проверяем inline-валидацию, Esc и невоскрешение удалённой активной сессии
        from PySide6.QtCore import QEvent
        from PySide6.QtGui import QKeyEvent
        from backend.state_store import local_history_key

        win._mode = "start"
        win.stack.setCurrentIndex(0)
        ok_bad = win.open_target("rutracker.org/forum/viewtopic.php?t=12345", from_input=True)
        assert ok_bad is False, "Невалидная строка не должна открываться"
        assert win._mode == "start", "При невалидном вводе нельзя уходить в плеер"
        assert win.lbl_input_feedback.isVisible(), "Должна отображаться inline-ошибка под полем ввода"
        esc_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        win.keyPressEvent(esc_ev)
        assert not win.lbl_input_feedback.isVisible(), "Esc должен скрывать inline-ошибку на стартовом экране"

        fake_video = work_dir / "sample_active.mkv"
        fake_video.write_bytes(b"\x00" * 16)
        win.open_local_video(fake_video, build_playlist=False)
        win.mpv.position = 25.0
        win.mpv.duration = 120.0
        win.go_home()
        vkey = local_history_key(fake_video)
        entry = backend.store.get_progress(vkey)
        assert entry is not None, "После go_home запись локального видео должна быть в истории"
        win._remove_history_item(entry, delete_files=False)
        assert backend.store.get_progress(vkey) is None, "Запись должна удалиться из истории"
        assert win._source_kind == "", "Активная сессия удалённой записи должна остановиться"
        win._save_progress()
        assert backend.store.get_progress(vkey) is None, "Удалённая запись не должна воскресать после _save_progress()"

        backend.store.update_settings(window_x=120, window_y=80, last_open_dir=str(work_dir))
        s_after = backend.store.get_settings()
        assert s_after.get("window_x") == 120 and s_after.get("window_y") == 80
        assert s_after.get("last_open_dir") == str(work_dir)

        # Проверки Группы 2: пустая история, сортировка, бейдж «Просмотрено», скрытие .mkv, футер, inspect_torrent_files
        from PySide6.QtWidgets import QProgressBar
        from backend.torrent_manager import inspect_torrent_files

        win._refresh_history()
        assert win.history_empty_card.isVisible() or not win.history_section.isVisible(), (
            "При пустой истории должна скрываться history_section и показываться history_empty_card"
        )
        assert "Кэш:" in win.lbl_footer_cache.text() and "свободно" in win.lbl_footer_cache.text(), (
            f"Футер должен показывать кэш и свободное место на диске, получено: '{win.lbl_footer_cache.text()}'"
        )
        assert "Раздача" in win.lbl_footer_net.text(), (
            f"Футер должен показывать состояние раздачи и интерфейс, получено: '{win.lbl_footer_net.text()}'"
        )
        assert str(backend.store.get_download_dir()) in win.btn_open_dl.toolTip(), (
            f"Путь папки загрузок должен быть в подсказке кнопки открытия папки, получено: '{win.btn_open_dl.toolTip()}'"
        )

        (work_dir / "movie_done").mkdir(parents=True, exist_ok=True)
        (work_dir / "series_wip").mkdir(parents=True, exist_ok=True)
        f_done = work_dir / "movie_done" / "Movie.Done.2024.mkv"
        f_wip = work_dir / "series_wip" / "Series.S01E03.mkv"
        f_done.write_bytes(b"\x00" * 16)
        f_wip.write_bytes(b"\x00" * 16)
        k_done = local_history_key(f_done)
        k_wip = local_history_key(f_wip)
        backend.store.update_progress(k_wip, f_wip.name, position_sec=40.0, duration_sec=600.0, magnet_or_source=str(f_wip), source_kind="local")
        backend.store.update_progress(k_done, f_done.name, position_sec=590.0, duration_sec=600.0, magnet_or_source=str(f_done), source_kind="local", completed=True)
        win._refresh_history()
        assert not win.continue_card.isHidden(), "Самая свежая незавершённая запись должна быть в ContinueCard"
        assert win.continue_card.lbl_title.text() == "Series", (
            f"Расширение .mkv и маркер серии должны скрываться в ContinueCard, получено: '{win.continue_card.lbl_title.text()}'"
        )
        assert win.history_list.count() == 1, "Запись из ContinueCard не должна повторяться в списке «Недавнее»"
        done_item = win.history_list.item(0)
        done_data = done_item.data(Qt.ItemDataRole.UserRole)
        assert done_data["info_hash"] == k_done
        done_widget = win.history_list.itemWidget(done_item)
        assert done_widget is not None and len(done_widget.findChildren(QProgressBar)) == 0, (
            "У просмотренной карточки не должно быть 100%-полосы прогресса"
        )

        # Проверяем inspect_torrent_files (натуральная сортировка + фильтр sample)
        t_root = work_dir / "Pack"
        t_root.mkdir(parents=True, exist_ok=True)
        (t_root / "Ep10.mkv").write_bytes(b"a" * 1024)
        (t_root / "Ep2.mkv").write_bytes(b"b" * 1024)
        fs = lt.file_storage()
        lt.add_files(fs, str(t_root))
        t_obj = lt.create_torrent(fs)
        lt.set_piece_hashes(t_obj, str(work_dir))
        meta = inspect_torrent_files(lt.bencode(t_obj.generate()))
        assert meta is not None and len(meta["episodes"]) == 2
        assert [ep["name"] for ep in meta["episodes"]] == ["Ep2.mkv", "Ep10.mkv"], (
            f"Нарушена натуральная сортировка в inspect_torrent_files: {meta['episodes']}"
        )

        # Проверки Этапа 1: потокобезопасность StateStore (RLock + уникальные temp-файлы)
        import threading as _threading
        errors_ts: list[Exception] = []

        def _stress_store(tid: int) -> None:
            try:
                for step_i in range(25):
                    ih_s = f"stress_{tid}_{step_i}"
                    backend.store.update_progress(ih_s, f"Item {ih_s}", position_sec=10.0 + step_i, duration_sec=300.0)
                    backend.store.register_managed_download(work_dir / f"f_{tid}_{step_i}.mkv", info_hash=ih_s)
                    backend.store.update_settings(volume=50.0 + (step_i % 50))
            except Exception as exc:
                errors_ts.append(exc)

        workers = [_threading.Thread(target=_stress_store, args=(i,)) for i in range(4)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(timeout=15.0)
        assert not errors_ts, f"Ошибки при конкурентной записи в StateStore: {errors_ts}"

        # Проверки Этапа 1: _sync_upload_limit и pinned-куски в TorrentManager
        from backend.torrent_manager import UPLOAD_LIMIT_WHILE_DOWNLOADING
        tm_unit = backend.torrent

        def _check_upload_limit() -> None:
            prev_seed = tm_unit._seeding_enabled
            tm_unit._seeding_enabled = False
            tm_unit._current_upload_limit = None
            tm_unit._sync_upload_limit(True)
            assert tm_unit._current_upload_limit == UPLOAD_LIMIT_WHILE_DOWNLOADING, (
                f"Ожидался лимит {UPLOAD_LIMIT_WHILE_DOWNLOADING}, получено {tm_unit._current_upload_limit}"
            )
            tm_unit._sync_upload_limit(False)
            assert tm_unit._current_upload_limit == 1024, (
                f"После завершения загрузки лимит должен снижаться до 1024, получено {tm_unit._current_upload_limit}"
            )
            tm_unit.set_seeding_enabled(True)
            assert tm_unit._current_upload_limit == 0, (
                f"При seeding_enabled=True лимит должен быть 0, получено {tm_unit._current_upload_limit}"
            )
            tm_unit.set_seeding_enabled(prev_seed)

        backend.call_sync(_check_upload_limit)

        # Проверки Этапа 2: обрезка истории (MAX_HISTORY_ENTRIES) и удаление .torrent/.fastresume
        from backend.state_store import MAX_HISTORY_ENTRIES, StateStore as _StateStore2
        st2 = _StateStore2(work_dir / "prune_root", data_dir=work_dir / "prune_data", download_dir=work_dir / "prune_dl")
        for idx_h in range(MAX_HISTORY_ENTRIES + 5):
            st2.update_progress(f"prune_{idx_h:04d}", f"Item {idx_h}", position_sec=10.0, duration_sec=100.0)
        assert len(st2._state["history"]) == MAX_HISTORY_ENTRIES, (
            f"Ожидалось {MAX_HISTORY_ENTRIES} записей, получено {len(st2._state['history'])}"
        )
        t_copy = st2.save_torrent_copy("deadbeef00", b"123")
        st2.update_progress("deadbeef00", "TempTorrent", position_sec=10.0, duration_sec=100.0, source_kind="torrent_file")
        assert t_copy.is_file()
        st2.remove_history_entry("deadbeef00")
        assert not t_copy.exists(), "При удалении из истории должен удаляться кэшированный .torrent"

        # Проверка переносимости PlayTorr.spec
        spec_text = (PROJECT_ROOT / "PlayTorr.spec").read_text(encoding="utf-8")
        assert "SPECPATH" in spec_text and "C:/" not in spec_text and "Users" not in spec_text, (
            "PlayTorr.spec должен использовать относительные пути через SPECPATH"
        )

        win.close()
        app.processEvents()
        print(f"      OK: {len(ICONS)} SVG-иконок, video={win.video_surface.width()}x{win.video_surface.height()}, оптимизации и spec OK")
    finally:
        backend.shutdown()
        shutil.rmtree(work_dir, ignore_errors=True)


def test_head_and_prefetch() -> None:
    print("[3/7] Проверка HEAD /api/raw, переиспользования торрента, безопасного кэша и Next-Episode Prefetch...")
    work_dir = Path(tempfile.mkdtemp(prefix="tvp_prefetch_"))
    seeder: lt.session | None = None
    backend: EmbeddedBackendServer | None = None
    try:
        src = work_dir / "src" / "TwoEps"
        src.mkdir(parents=True, exist_ok=True)
        (src / "Show.S01E01.mkv").write_bytes(b"1" * (65536 * 6))
        (src / "Show.S01E02.mkv").write_bytes(b"2" * (65536 * 6))

        fs = lt.file_storage()
        lt.add_files(fs, str(src))
        t = lt.create_torrent(fs, piece_size=65536)
        lt.set_piece_hashes(t, str(src.parent))
        raw_torrent = lt.bencode(t.generate())
        ti = lt.torrent_info(lt.bdecode(raw_torrent))

        seed_port = _free_port()
        seeder = lt.session({"listen_interfaces": f"127.0.0.1:{seed_port}", "enable_dht": False, "enable_lsd": False})
        sp = lt.add_torrent_params()
        sp.ti = ti
        sp.save_path = str(src.parent)
        sh = seeder.add_torrent(sp)
        while not sh.status().is_seeding:
            time.sleep(0.05)

        backend = EmbeddedBackendServer(port=0, data_dir=work_dir / "data", download_dir=work_dir / "dl")
        backend.start()

        st = backend.call_async(
            backend.torrent.add_torrent_bytes(raw_torrent, source_name="two.torrent", extra_peers=[("127.0.0.1", seed_port)])
        )
        ih = st["info_hash"]
        url = backend.raw_stream_url(ih, 0, "Show.S01E01.mkv")

        # Проверка HEAD через стандартный urllib.request (без зависимости от requests)
        req_head = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req_head, timeout=5) as hr:
            assert hr.status == 200, f"HEAD status={hr.status}"
            assert hr.headers.get("Accept-Ranges") == "bytes"
            assert "matroska" in hr.headers.get("Content-Type", "")

        # Ждём 100% 1-й серии и автоматического старта предзагрузки 2-й серии
        prefetched = False
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            cur = backend.torrent.get_status()
            eps = cur["episodes"]
            if eps[0]["progress"] >= 1.0 and (eps[1]["progress"] > 0 or eps[1].get("is_prefetching")):
                prefetched = True
                break
            time.sleep(0.15)
        assert prefetched, f"Предзагрузка 2-й серии не запустилась: {backend.torrent.get_status()['episodes']}"

        # Проверяем, что file_priority активного и уже начатых файлов >= 1 (без partfile-ошибки)
        h_chk = backend.torrent._handle
        assert h_chk is not None and h_chk.file_priority(0) > 0, (
            f"У активного файла должен быть file_priority > 0, получено {h_chk.file_priority(0) if h_chk else None}"
        )
        backend.torrent.select_episode(1)
        assert h_chk.file_priority(1) > 0 and h_chk.file_priority(0) > 0, (
            f"При переключении серий обе серии с данными должны иметь file_priority > 0: "
            f"{h_chk.file_priority(0)}, {h_chk.file_priority(1)}"
        )
        backend.torrent.select_episode(0)
        assert backend.torrent.get_status()["error"] is None, f"Ошибка торрента: {backend.torrent.get_status()['error']}"

        # Проверка сохранения и мгновенного восстановления fastresume без сидеров
        backend.shutdown()
        backend = None
        resume_file = work_dir / "data" / "resume" / f"{ih}.fastresume"
        assert resume_file.is_file() and resume_file.stat().st_size > 0, (
            f"Файл fastresume не создан: {resume_file}"
        )
        backend2 = EmbeddedBackendServer(port=0, data_dir=work_dir / "data", download_dir=work_dir / "dl")
        backend2.start()
        try:
            st2 = backend2.call_async(
                backend2.torrent.add_torrent_bytes(raw_torrent, source_name="two.torrent", extra_peers=None)
            )
            assert st2["state"] != "checking_files", f"Повторное открытие запустило checking_files: {st2}"
            assert st2["file_progress"] >= 1.0, (
                f"fastresume не восстановил прогресс 1-й серии без сидеров: {st2['file_progress']}"
            )

            # Проверка переиспользования активного торрента (без пересоздания хэндла)
            orig_handle = backend2.torrent._handle
            st_reuse = backend2.call_async(
                backend2.torrent.add_torrent_bytes(raw_torrent, source_name="two.torrent", preferred_file_index=0)
            )
            assert backend2.torrent._handle == orig_handle, "Активный торрент не должен пересоздаваться при том же info_hash!"
            assert st_reuse["info_hash"] == ih

            # Проверка безопасной очистки кэша (посторонний файл пользователя обязан выжить)
            user_file = work_dir / "dl" / "my_personal_file.txt"
            user_file.write_text("KEEP ME", encoding="utf-8")
            freed = backend2.clear_cache_sync()
            assert freed > 0, "Ожидалось освобождение байтов кэша торрента"
            assert user_file.is_file() and user_file.read_text(encoding="utf-8") == "KEEP ME", (
                "КРИТИЧЕСКИЙ БАГ: очистка кэша удалила посторонний файл пользователя!"
            )
            assert not (work_dir / "dl" / "TwoEps").exists(), "Папка управляемого торрента должна быть удалена"
        finally:
            backend2.shutdown()

        print("      OK: HEAD=200 (matroska), Next-Episode Prefetch, fastresume, reuse и безопасный кэш активны")
    finally:
        if backend is not None:
            backend.shutdown()
        if seeder is not None:
            del seeder
        shutil.rmtree(work_dir, ignore_errors=True)


def test_mp4_index_and_local_playlist() -> None:
    print("[4/7] Проверка mp4_index.py, удаления из истории и автоплейлиста локальной папки...")

    def _box(btype: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", 8 + len(payload)) + btype + payload

    # Синтетический moov с одной видеодорожкой (2 кадра/чанка: t=0s @ off=100, t=2s @ off=5100)
    mdhd = _box(b"mdhd", struct.pack(">IIII", 0, 0, 0, 1000))
    hdlr = _box(b"hdlr", struct.pack(">II", 0, 0) + b"vide" + b"\x00" * 12)
    stts = _box(b"stts", struct.pack(">IIII", 0, 1, 3, 2000))
    stsc = _box(b"stsc", struct.pack(">IIIII", 0, 1, 1, 1, 1))
    stsz = _box(b"stsz", struct.pack(">III", 0, 5000, 3))
    stco = _box(b"stco", struct.pack(">IIIII", 0, 3, 100, 5100, 10100))
    stss = _box(b"stss", struct.pack(">IIII", 0, 2, 1, 3))
    stbl = _box(b"stbl", stts + stsc + stsz + stco + stss)
    minf = _box(b"minf", stbl)
    mdia = _box(b"mdia", mdhd + hdlr + minf)
    trak = _box(b"trak", mdia)
    moov_payload = trak

    pts = parse_moov_bytes(moov_payload, min_step_sec=1.0)
    assert len(pts) == 2, f"Ожидалось 2 ключевые точки MP4, получено: {pts}"
    assert pts[0] == (0.0, 100) and pts[1] == (4.0, 10100), f"Неверные точки MP4: {pts}"

    # Проверка удаления из истории и локального автоплейлиста
    from PySide6.QtWidgets import QApplication
    from backend.state_store import StateStore, local_history_key
    from desktop.ui_main import MainWindow

    work_dir = Path(tempfile.mkdtemp(prefix="tvp_local_pl_"))
    try:
        series_dir = work_dir / "Season1"
        series_dir.mkdir(parents=True, exist_ok=True)
        ep1 = series_dir / "Show E01.mkv"
        ep2 = series_dir / "Show E02.mkv"
        ep10 = series_dir / "Show E10.mkv"
        for f in (ep1, ep2, ep10):
            f.write_bytes(b"v" * 256)

        store = StateStore(work_dir, data_dir=work_dir / "data", download_dir=work_dir / "dl")
        k1 = local_history_key(ep1)
        store.update_progress(k1, ep1.name, position_sec=40.0, duration_sec=600.0, source_kind="local", magnet_or_source=str(ep1))
        assert store.get_progress(k1) is not None
        assert store.remove_history_entry(k1) is not None
        assert store.get_progress(k1) is None

        app = QApplication.instance() or QApplication([])
        backend = EmbeddedBackendServer(port=0, data_dir=work_dir / "data", download_dir=work_dir / "dl")
        backend.start()
        try:
            win = MainWindow(backend)
            win._mpv_started = True
            win.mpv.load_url = lambda url, start_sec=0.0: None
            win.open_local_video(ep1)
            names = [e["name"] for e in win._episodes]
            assert names == ["Show E01.mkv", "Show E02.mkv", "Show E10.mkv"], f"Неверная натуральная сортировка: {names}"
            win.close()
            app.processEvents()
        finally:
            backend.shutdown()
        print("      OK: mp4_index.py, remove_history_entry и локальный плейлист работают")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def test_auto_resume_and_history() -> None:
    print("[5/7] Проверка авто-возобновления, раздельного прогресса серий, копий .torrent и локальных файлов...")
    import json
    from PySide6.QtWidgets import QApplication
    from backend.state_store import (
        StateStore,
        compute_resume_position,
        is_position_completed,
        local_history_key,
    )
    from backend.torrent_manager import (
        extract_info_hash_from_magnet,
        extract_info_hash_from_torrent_bytes,
    )
    from desktop.ui_main import MainWindow

    # 1. Граничные условия compute_resume_position / is_position_completed
    assert compute_resume_position(None, 3600.0) == 0.0
    assert compute_resume_position(3.5, 3600.0) == 0.0
    assert compute_resume_position(442.15, 3689.54) == 442.15
    assert compute_resume_position(3675.0, 3689.54) == 0.0
    assert compute_resume_position(3560.0, 3689.54) == 0.0  # > 96%
    assert compute_resume_position(442.15, 3689.54, completed=True) == 0.0
    assert is_position_completed(3675.0, 3689.54) is True
    assert is_position_completed(442.15, 3689.54) is False

    # 2. Обратная совместимость со старым state.json (без episodes и magnet_or_source)
    work_dir = Path(tempfile.mkdtemp(prefix="tvp_resume_"))
    try:
        data_dir = work_dir / "data"
        dl_dir = work_dir / "dl"
        data_dir.mkdir(parents=True, exist_ok=True)
        old_ih = "8eeaa5a664b6b328a72a5f5e46c84fe3b758abeb"
        old_state = {
            "settings": {"download_dir": str(dl_dir), "cleanup_on_exit": False, "seeding_enabled": False},
            "history": {
                old_ih: {
                    "info_hash": old_ih,
                    "name": "Harry.Potter.S01",
                    "episode_file_index": 0,
                    "episode_name": "E01.mkv",
                    "position_sec": 442.15,
                    "duration_sec": 3689.54,
                    "updated_at": 1798238882.0,
                }
            },
        }
        (data_dir / "state.json").write_text(json.dumps(old_state), encoding="utf-8")

        store = StateStore(work_dir, data_dir=data_dir, download_dir=dl_dir)
        assert store.get_resume_position(old_ih, 0) == 442.15
        assert store.get_resume_position(old_ih, 1) == 0.0

        # Сохранение прогресса 2-й серии не должно затирать 1-ю
        store.update_progress(old_ih, "Harry.Potter.S01", episode_file_index=1, episode_name="E02.mkv", position_sec=120.5, duration_sec=3600.0)
        assert store.get_resume_position(old_ih, 0) == 442.15
        assert store.get_resume_position(old_ih, 1) == 120.5
        assert store.get_progress(old_ih)["episode_file_index"] == 1

        # Парсинг info_hash из magnet
        assert extract_info_hash_from_magnet(f"magnet:?xt=urn:btih:{old_ih.upper()}&dn=Test") == old_ih

        # Реальный .torrent с 2 сериями
        src = work_dir / "src" / "Series"
        src.mkdir(parents=True, exist_ok=True)
        (src / "S01E01.mkv").write_bytes(b"a" * (65536 * 2))
        (src / "S01E02.mkv").write_bytes(b"b" * (65536 * 2))
        fs = lt.file_storage()
        lt.add_files(fs, str(src))
        t = lt.create_torrent(fs, piece_size=65536)
        lt.set_piece_hashes(t, str(src.parent))
        raw_torrent = lt.bencode(t.generate())
        t_path = work_dir / "series.torrent"
        t_path.write_bytes(raw_torrent)
        real_ih = extract_info_hash_from_torrent_bytes(raw_torrent)
        assert real_ih is not None

        # Локальный видеофайл + проверка MainWindow
        local_video = work_dir / "Movie.mkv"
        local_video.write_bytes(b"v" * 1024)
        lkey1 = local_history_key(local_video)
        lkey2 = local_history_key(str(local_video).upper())
        assert lkey1 == lkey2, "Ключ локального файла не должен зависеть от регистра на Windows"

        app = QApplication.instance() or QApplication([])
        backend = EmbeddedBackendServer(port=0, data_dir=data_dir, download_dir=dl_dir)
        backend.start()
        try:
            win = MainWindow(backend)
            win._mpv_started = True
            loaded_calls: list[tuple[str, float]] = []
            seek_calls: list[float] = []
            win.mpv.load_url = lambda url, start_sec=0.0: loaded_calls.append((url, start_sec))
            win.mpv.seek = lambda sec, preview=False: seek_calls.append(sec)

            # Предзаписываем прогресс 2-й серии (file_index=1)
            backend.store.update_progress(
                real_ih,
                "Series",
                episode_file_index=1,
                episode_name="S01E02.mkv",
                position_sec=333.25,
                duration_sec=1200.0,
            )

            win.open_torrent_file(t_path)
            win._poll_torrent_status()
            app.processEvents()

            assert win._active_file_index == 1, f"Должна открыться сохранённая серия 1, а не {win._active_file_index}"
            assert loaded_calls and abs(loaded_calls[-1][1] - 333.25) < 0.01, f"Неверный start_sec: {loaded_calls}"
            assert win._pending_resume_sec == 333.25
            assert "05:33" in win._osc_resume_text, f"Ожидалось 05:33 в _osc_resume_text, получено: '{win._osc_resume_text}'"

            # Нельзя затирать прогресс, пока автоперемотка ещё не приземлилась
            win.mpv.position = 0.0
            win._save_progress()
            assert backend.store.get_resume_position(real_ih, 1) == 333.25

            # Клик «Начать сначала» до fileLoaded перезагружает поток с start_sec=0.0
            win._on_restart_clicked()
            assert loaded_calls and abs(loaded_calls[-1][1] - 0.0) < 0.01, f"Ожидался reload с 0.0: {loaded_calls}"
            assert backend.store.get_resume_position(real_ih, 1) == 0.0
            # После fileLoaded кнопка «Начать сначала» делает seek(0.0)
            win._file_loaded_for_key = win._source_key
            win._on_restart_clicked()
            assert seek_calls and seek_calls[-1] == 0.0

            # Проверяем копию .torrent и запись в списке «Недавние просмотры»
            saved_entry = backend.store.get_progress(real_ih)
            assert saved_entry is not None and saved_entry.get("source_kind") == "torrent_file"
            assert backend.store.resolve_torrent_copy(saved_entry) is not None

            # Открываем локальное видео с сохранённой позицией
            backend.store.update_progress(
                lkey1,
                local_video.name,
                position_sec=95.0,
                duration_sec=600.0,
                magnet_or_source=str(local_video.resolve()),
                source_kind="local",
            )
            win.open_local_video(local_video)
            assert abs(loaded_calls[-1][1] - 95.0) < 0.01
            assert "01:35" in win._osc_resume_text, f"Ожидалось 01:35 в _osc_resume_text, получено: '{win._osc_resume_text}'"

            # История должна содержать и .torrent, и локальное видео (в активной карточке или списке)
            win._mode = "start"
            win._refresh_active_session_banner()
            win._refresh_history()
            labels = [win.history_list.item(i).text() for i in range(win.history_list.count())]
            all_titles = labels + (
                [win.active_session_card.lbl_title.text()] if not win.active_session_card.isHidden() else []
            )
            assert any("Series" in lb for lb in all_titles), f"Нет .torrent в истории: {all_titles}"
            assert any("Movie" in lb and "Movie.mkv" not in lb for lb in all_titles), (
                f"Нет локального файла (без .mkv) в истории: {all_titles}"
            )

            # Проверка единого брендинга PlayTorr
            assert win.windowTitle() == "PlayTorr", f"Ожидался заголовок PlayTorr, получено: {win.windowTitle()}"

            # Проверка группировки локальных сериалов и панели поиска/фильтров истории
            series_dir = work_dir / "LocalShow"
            series_dir.mkdir(parents=True, exist_ok=True)
            ep1_f = series_dir / "LocalShow.S01E01.mkv"
            ep2_f = series_dir / "LocalShow.S01E02.mkv"
            ep1_f.write_bytes(b"\x00" * 1024)
            ep2_f.write_bytes(b"\x00" * 1024)
            backend.store.update_progress(
                local_history_key(ep1_f),
                ep1_f.name,
                position_sec=120.0,
                duration_sec=1200.0,
                magnet_or_source=str(ep1_f.resolve()),
                source_kind="local",
            )
            backend.store.update_progress(
                local_history_key(ep2_f),
                ep2_f.name,
                position_sec=30.0,
                duration_sec=1200.0,
                magnet_or_source=str(ep2_f.resolve()),
                source_kind="local",
            )
            win._refresh_history()
            g_labels = [win.history_list.item(i).text() for i in range(win.history_list.count())]
            local_show_cards = [lb for lb in g_labels if "LocalShow" in lb]
            assert len(local_show_cards) == 1 and "2 сер." in local_show_cards[0], (
                f"Локальный сериал должен группироваться в одну карточку: {g_labels}"
            )

            # Добавляем ещё записей: при < 10 history_filter_bar скрыт, при >= 10 виден
            for idx_m in range(3):
                backend.store.update_progress(
                    f"{idx_m + 1:040d}",
                    f"MagnetRelease{idx_m}",
                    position_sec=10.0,
                    duration_sec=600.0,
                    magnet_or_source=f"magnet:?xt=urn:btih:{idx_m + 1:040d}",
                    source_kind="magnet",
                )
            win._stop_active_session(save_progress=False)
            win._refresh_history()
            assert win.history_filter_bar.isHidden(), "history_filter_bar должен быть скрыт при < 10 записях"
            for idx_m in range(3, 8):
                backend.store.update_progress(
                    f"{idx_m + 1:040d}",
                    f"MagnetRelease{idx_m}",
                    position_sec=10.0,
                    duration_sec=600.0,
                    magnet_or_source=f"magnet:?xt=urn:btih:{idx_m + 1:040d}",
                    source_kind="magnet",
                )
            win._refresh_history()
            assert not win.history_filter_bar.isHidden(), "history_filter_bar должен быть виден при >= 10 записях"
            win._history_filter_buttons["local"].setChecked(True)
            app.processEvents()
            f_local = [win.history_list.item(i).text() for i in range(win.history_list.count())]
            assert len(f_local) == 2, f"Фильтр 'Локальные' вернул неверное число карточек: {f_local}"
            win.history_search_input.setText("LocalShow")
            app.processEvents()
            assert win.history_list.count() == 1, "Поиск по истории не отфильтровал LocalShow"
            win.history_search_input.clear()
            win._history_filter_buttons["all"].setChecked(True)
            app.processEvents()

            # Проверка clear_managed_path (сохранение истории при сбросе пути на диске)
            backend.store.update_progress(
                "0" * 40,
                "DiskCleanTest",
                position_sec=45.0,
                duration_sec=600.0,
                magnet_or_source="magnet:?xt=urn:btih:" + "0" * 40,
                source_kind="magnet",
            )
            backend.store._state["history"]["0" * 40]["managed_path"] = str(work_dir / "fake_dl")
            backend.store.clear_managed_path("0" * 40)
            cleaned_entry = backend.store.get_progress("0" * 40)
            assert cleaned_entry is not None and cleaned_entry.get("managed_path") is None
            assert cleaned_entry.get("position_sec") == 45.0

            # Проверка EpisodePickerDialog: видимые карточки строк и склонение подзаголовка
            from PySide6.QtWidgets import QLabel as _QLabel
            from desktop.dialogs import EpisodePickerDialog
            from desktop.start_view import ElidedLabel as _ElidedLabel
            picker = EpisodePickerDialog(
                title="Test.Release.2160p",
                episodes=[
                    {"index": 0, "file_index": 0, "name": "S01E01.mkv", "rel_path": "Season 1/S01E01.mkv", "size": 7_500_000_000},
                    {"index": 1, "file_index": 1, "name": "S01E02.mkv", "rel_path": "S01E02.mkv", "size": 7_100_000_000},
                ],
                store=backend.store,
                info_hash=real_ih,
                default_file_index=1,
                parent=win,
            )
            assert picker.list_widget.objectName() == "episodePickerList"
            assert picker.list_widget.count() == 2
            sub_texts = [lbl.text() for lbl in picker.findChildren(_QLabel)]
            assert any("2 видеофайла" in t for t in sub_texts), f"Неверное склонение в подзаголовке: {sub_texts}"
            for i in range(picker.list_widget.count()):
                it = picker.list_widget.item(i)
                w = picker.list_widget.itemWidget(it)
                assert w is not None, f"У элемента {i} отсутствует itemWidget"
                elided_texts = [el.text().strip() for el in w.findChildren(_ElidedLabel)]
                assert any(t for t in elided_texts), f"У элемента {i} пустой ElidedLabel: {elided_texts}"
            picker.close()

            # Проверка авто-перемотки и отсутствия утечки start в реальном mpv.exe
            if shutil.which("ffmpeg"):
                sample_mp4 = work_dir / "sample.mp4"
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc=duration=10:size=320x240:rate=24",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "24",
                        str(sample_mp4),
                    ],
                    check=True,
                )
                from desktop.mpv_controller import MpvController, find_osc_script
                osc_path = find_osc_script()
                assert osc_path.is_file(), f"Не найден {osc_path}"
                real_mpv = MpvController()
                pongs: list[list] = []
                real_mpv.clientMessage.connect(lambda args: pongs.append(args))
                try:
                    real_mpv.start(int(win.video_surface.winId()), native_osc=True)
                    real_mpv.send_osc_state(
                        {
                            "title": "Тестовое видео с кириллицей (4K HDR)",
                            "source_kind": "torrent",
                            "speed_text": "↓ 5.0 МБ/с",
                            "peers_text": "Пиры: 4 / Сиды: 2",
                            "prog_text": "30%",
                            "downloaded_ranges": [[0.0, 0.3], [0.5, 0.6]],
                            "chapters": [{"start": 0.0, "end": 5.0, "title": "Заставка"}, {"start": 5.0, "end": 10.0, "title": "Серия 1"}],
                            "audio_tracks": [{"id": 1, "label": "1. Русский — LostFilm (EAC3 5.1)", "selected": True}],
                            "sub_tracks": [{"id": 1, "label": "1. Русский [Forced] (ASS)", "selected": False}],
                            "episodes": [{"index": 0, "name": "Серия 1.mkv", "size_text": "1.2 ГБ", "status_text": "Загружено 30%", "watch_text": "на 05:33", "watch_pct": 45, "watch_done": False, "progress_pct": 30, "is_active": True}],
                        }
                    )
                    real_mpv.send_osc_command("open-menu-audio")
                    real_mpv.send_osc_command("open-menu-sub")
                    real_mpv.send_osc_command("close-drawer")
                    real_mpv.ping_osc("verify")
                    pong_deadline = time.monotonic() + 3.0
                    while time.monotonic() < pong_deadline and not any(
                        a[:3] == ["tvp-action", "pong", "verify"] for a in pongs
                    ):
                        app.processEvents()
                        time.sleep(0.05)
                    assert any(a[:3] == ["tvp-action", "pong", "verify"] for a in pongs), (
                        f"mpv_osc.lua не ответил на ping! pongs={pongs}"
                    )
                    # Проверка IPC-проброса мыши и команд в Lua-OSC
                    real_mpv.send_osc_mouse("move", 0.5, 0.95)
                    real_mpv.send_osc_mouse("down", 0.5, 0.95, "left")
                    real_mpv.send_osc_mouse("up", 0.5, 0.95, "left")
                    real_mpv.send_osc_command("toggle-drawer")
                    real_mpv.send_osc_command("toggle-help")
                    real_mpv.send_osc_command("reset-ui")
                    real_mpv.ping_osc("verify_mouse")
                    pong_deadline = time.monotonic() + 3.0
                    while time.monotonic() < pong_deadline and not any(
                        a[:3] == ["tvp-action", "pong", "verify_mouse"] for a in pongs
                    ):
                        app.processEvents()
                        time.sleep(0.05)
                    assert any(a[:3] == ["tvp-action", "pong", "verify_mouse"] for a in pongs), (
                        f"mpv_osc.lua не ответил на verify_mouse! pongs={pongs}"
                    )
                    real_mpv.load_url(str(sample_mp4), start_sec=5.0)
                    deadline = time.monotonic() + 8.0
                    pos_resumed = 0.0
                    while time.monotonic() < deadline:
                        app.processEvents()
                        if real_mpv.position >= 4.0:
                            pos_resumed = real_mpv.position
                            break
                        time.sleep(0.05)
                    assert pos_resumed >= 4.0, f"mpv не стартовал с 5.0с (pos={pos_resumed})"

                    real_mpv.load_url(str(sample_mp4), start_sec=0.0)
                    # Ждём сброса file-loaded и нового кадра с начала файла
                    time.sleep(0.5)
                    pos_fresh = float(real_mpv.get_property("time-pos") or 0.0)
                    assert pos_fresh < 2.5, f"Опция start утекла на следующий файл! pos={pos_fresh}"
                finally:
                    real_mpv.stop()

            win.close()
            app.processEvents()
        finally:
            backend.shutdown()
        print("      OK: авто-возобновление, раздельная история серий, .torrent-копии, локальные файлы и mpv start проверены")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def test_exe_self_test() -> None:
    exe_path = PROJECT_ROOT / "dist" / "PlayTorr" / "PlayTorr.exe"
    if not exe_path.is_file():
        print("[6/7] Пропуск теста .exe (ещё не собран)")
        return
    print(f"[6/7] Запуск {exe_path} --self-test ...")
    tmp = Path(tempfile.mkdtemp(prefix="tvp_selftest_"))
    try:
        proc = subprocess.run(
            [str(exe_path), "--self-test", "--data-dir", str(tmp / "data"), "--download-dir", str(tmp / "dl")],
            timeout=30,
        )
        txt_path = tmp / "data" / "self_test.txt"
        result_text = txt_path.read_text(encoding="utf-8").strip() if txt_path.is_file() else "NO REPORT"
        assert proc.returncode == 0 and "SELF_TEST_OK" in result_text, f"rc={proc.returncode} report={result_text}"
        print(f"      OK: {result_text}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _ebml_vint_size(n: int) -> bytes:
    if n < 0x7F:
        return bytes([0x80 | n])
    if n < 0x3FFF:
        return bytes([0x40 | (n >> 8), n & 0xFF])
    raise ValueError(f"size too large for helper: {n}")


def _ebml_elem(eid_bytes: bytes, body: bytes) -> bytes:
    return eid_bytes + _ebml_vint_size(len(body)) + body


def test_stage4_features() -> None:
    """Проверяет Этап 4: сложный MKV (SeekHead chain + tail Cues), LRU-квоту, лимиты скорости и языки."""
    import time as _time
    from backend.mkv_index import (
        ID_CUES,
        ID_SEEKHEAD,
        find_cues_in_tail,
        parse_cues,
        parse_seekhead_entries,
        parse_segment_head,
    )
    from app import EmbeddedBackendServer, enforce_cache_quota
    from backend.state_store import StateStore

    # 1) Цепочка SeekHead -> SeekHead -> Cues
    cues_body = (
        _ebml_elem(b"\xbb", _ebml_elem(b"\xb3", (0).to_bytes(2, "big")) + _ebml_elem(b"\xb7", _ebml_elem(b"\xf1", (1000).to_bytes(2, "big"))))
        + _ebml_elem(b"\xbb", _ebml_elem(b"\xb3", (5000).to_bytes(2, "big")) + _ebml_elem(b"\xb7", _ebml_elem(b"\xf1", (50000).to_bytes(2, "big"))))
    )
    cues_elem = _ebml_elem(b"\x1c\x53\xbb\x6b", cues_body)
    sec_sh_seek = _ebml_elem(
        b"\x4d\xbb",
        _ebml_elem(b"\x53\xab", ID_CUES.to_bytes(4, "big")) + _ebml_elem(b"\x53\xac", (12345).to_bytes(2, "big")),
    )
    sec_sh_elem = _ebml_elem(b"\x11\x4d\x9b\x74", sec_sh_seek)
    pri_sh_seek = _ebml_elem(
        b"\x4d\xbb",
        _ebml_elem(b"\x53\xab", ID_SEEKHEAD.to_bytes(4, "big")) + _ebml_elem(b"\x53\xac", (500).to_bytes(2, "big")),
    )
    pri_sh_elem = _ebml_elem(b"\x11\x4d\x9b\x74", pri_sh_seek)
    info_elem = _ebml_elem(b"\x15\x49\xa9\x66", _ebml_elem(b"\x2a\xd7\xb1", (1_000_000).to_bytes(4, "big")))
    mkv_head = _ebml_elem(b"\x18\x53\x80\x67", pri_sh_elem + info_elem + b"\x00" * 64)
    seg_info = parse_segment_head(mkv_head)
    assert seg_info is not None and seg_info["cues_rel"] is None
    assert 500 in seg_info["seekhead_rels"], f"Не найдена ссылка на вторичный SeekHead: {seg_info}"
    sh2_entries = parse_seekhead_entries(sec_sh_elem)
    assert (ID_CUES, 12345) in sh2_entries, f"Вторичный SeekHead не содержит Cues: {sh2_entries}"

    # 2) Поиск Cues в хвосте без SeekHead
    tail_buf = b"\x00" * 128 + cues_elem + b"\x00" * 16
    found_cues = find_cues_in_tail(tail_buf, tail_start_offset=1000, segment_start=100)
    assert found_cues == 1128, f"find_cues_in_tail вернул {found_cues}"
    pts = parse_cues(cues_elem, segment_start=100, timescale=1_000_000)
    assert len(pts) == 2 and pts[1][0] == 5.0 and pts[1][1] == 50100, f"Неверные точки Cues: {pts}"

    # 3) LRU-квота кэша + настройки скорости/языков + автовыбор дорожек
    tmp = Path(tempfile.mkdtemp(prefix="tvp_stage4_"))
    try:
        dl = tmp / "dl"
        dl.mkdir(parents=True, exist_ok=True)
        store = StateStore(PROJECT_ROOT, data_dir=tmp / "data", download_dir=dl)
        old_f = dl / "old_show.mkv"
        new_f = dl / "active_show.mkv"
        old_f.write_bytes(b"a" * 2048)
        new_f.write_bytes(b"b" * 2048)
        old_ih = "1" * 40
        new_ih = "2" * 40
        store.update_progress(old_ih, "OldShow", position_sec=100.0, duration_sec=600.0)
        _time.sleep(0.02)
        store.update_progress(new_ih, "ActiveShow", position_sec=200.0, duration_sec=600.0)
        store.register_managed_download(old_f, info_hash=old_ih)
        store.register_managed_download(new_f, info_hash=new_ih)
        freed = enforce_cache_quota(store, resume_dir=tmp / "data" / "resume", active_info_hash=new_ih, quota_bytes_override=2500)
        assert freed >= 2048, f"Ожидалось освобождение старой раздачи, freed={freed}"
        assert not old_f.exists() and new_f.exists(), "Старая должна удалиться, активная — остаться"
        assert store.get_progress(old_ih) is not None and store.get_progress(old_ih).get("position_sec") == 100.0

        store.update_settings(
            cache_quota_gb=50,
            download_limit_kbps=4096,
            upload_limit_kbps=512,
            preferred_audio_langs="ukr, rus, eng",
            preferred_sub_langs="rus, eng",
        )
        s = store.get_settings()
        assert s["cache_quota_gb"] == 50 and s["download_limit_kbps"] == 4096 and s["upload_limit_kbps"] == 512

        # Проверяем автомиграцию старых путей dist/TorrentVideoP -> dist/PlayTorr
        import json as _json
        mig_root = tmp / "dist"
        new_data = mig_root / "PlayTorr" / "data"
        new_dl = mig_root / "PlayTorr" / "downloads"
        old_dl = mig_root / "TorrentVideoP" / "downloads"
        old_data = mig_root / "TorrentVideoP" / "data"
        new_data.mkdir(parents=True, exist_ok=True)
        (new_data / "state.json").write_text(
            _json.dumps(
                {
                    "settings": {"download_dir": str(old_dl)},
                    "managed_downloads": [str(old_dl / "Show.mkv")],
                    "history": {
                        "a" * 40: {
                            "info_hash": "a" * 40,
                            "name": "Show",
                            "managed_path": str(old_dl / "Show.mkv"),
                            "torrent_file_path": str(old_data / "torrents" / f"{'a' * 40}.torrent"),
                        }
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        mig_store = StateStore(PROJECT_ROOT, data_dir=new_data, download_dir=new_dl)
        assert mig_store.get_settings()["download_dir"] == str(new_dl.resolve())
        assert mig_store.get_managed_downloads() == [(new_dl / "Show.mkv").resolve()]
        mig_hist = mig_store.get_progress("a" * 40)
        assert mig_hist is not None
        assert mig_hist["managed_path"] == str((new_dl / "Show.mkv").resolve())
        assert mig_hist["torrent_file_path"] == str((new_data / "torrents" / f"{'a' * 40}.torrent").resolve())
        assert not (mig_root / "TorrentVideoP").exists(), "Старая папка TorrentVideoP не должна создаваться"

        # Проверяем set_speed_limits и _apply_track_wishes
        backend = EmbeddedBackendServer(port=0, data_dir=tmp / "data", download_dir=dl)
        backend.start()
        try:
            backend.call_sync(backend.torrent.set_speed_limits, 2048, 256)
            assert backend.torrent._current_download_limit == 2048 * 1024

            import os as _os
            _os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
            from PySide6.QtWidgets import QApplication
            from desktop.ui_main import MainWindow

            app = QApplication.instance() or QApplication([])
            win = MainWindow(backend)
            picked_a: list[int] = []
            picked_s: list[int] = []
            win.mpv.set_audio = lambda tid: picked_a.append(int(tid))  # type: ignore[method-assign]
            win.mpv.set_subtitle = lambda tid: picked_s.append(int(tid))  # type: ignore[method-assign]
            win._source_key = "test_pref"
            win._file_loaded_for_key = "test_pref"
            win._audio_tracks = [
                {"id": 1, "lang": "eng", "label": "English", "selected": True},
                {"id": 2, "lang": "rus", "label": "Russian", "selected": False},
            ]
            win._sub_tracks = [
                {"id": 1, "lang": "rus", "forced": True, "label": "Russian Forced", "selected": False},
                {"id": 2, "lang": "rus", "forced": False, "label": "Russian Full", "selected": False},
            ]
            win._audio_wish = None
            win._sub_wish = None
            win._apply_track_wishes()
            assert picked_a == [2], f"Ожидался автовыбор rus аудио (id=2), получено {picked_a}"
            assert picked_s == [2], f"Ожидался автовыбор rus non-forced субтитров (id=2), получено {picked_s}"
            win.close()
            app.processEvents()
        finally:
            backend.shutdown()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("      OK: MKV SeekHead chain/tail Cues, LRU-квота, лимиты скорости и автовыбор языков работают")


def main() -> int:
    test_smart_features()
    test_ui_geometry_and_icons()
    test_head_and_prefetch()
    test_mp4_index_and_local_playlist()
    test_auto_resume_and_history()
    test_stage4_features()
    test_exe_self_test()
    print("[7/7] === ВСЕ DESKTOP-ПРОВЕРКИ УСПЕШНО ПРОЙДЕНЫ ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
