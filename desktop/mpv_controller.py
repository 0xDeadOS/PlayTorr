"""Контроллер встроенного mpv (JSON IPC поверх Windows Named Pipe)."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Signal

from backend.smart_features import MPV_UNNAMED, lang_display_ru, skip_kind, skip_label

logger = logging.getLogger("playtorr.mpv")

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def find_mpv_executable() -> Path:
    """Находит упакованный рядом с .exe или системный mpv.exe."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "vendor" / "mpv" / "mpv.exe")
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "vendor" / "mpv" / "mpv.exe")
        candidates.append(exe_dir / "_internal" / "vendor" / "mpv" / "mpv.exe")
        candidates.append(exe_dir / "mpv.exe")

    candidates.append(PROJECT_ROOT / "vendor" / "mpv" / "mpv.exe")

    which_mpv = shutil.which("mpv")
    if which_mpv:
        candidates.append(Path(which_mpv))

    choco_mpv = Path(r"C:\ProgramData\chocolatey\lib\mpvio.install\tools\mpv.exe")
    candidates.append(choco_mpv)

    for path in candidates:
        if path and path.is_file():
            return path
    raise FileNotFoundError(
        "Не найден mpv.exe. Убедитесь, что папка vendor/mpv/mpv.exe присутствует рядом с приложением."
    )


def find_osc_script() -> Path:
    """Находит встроенный Lua-скрипт нативного OSC (desktop/mpv_osc.lua)."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "desktop" / "mpv_osc.lua")
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "desktop" / "mpv_osc.lua")
        candidates.append(exe_dir / "_internal" / "desktop" / "mpv_osc.lua")
    candidates.append(PROJECT_ROOT / "desktop" / "mpv_osc.lua")
    for path in candidates:
        if path and path.is_file():
            return path
    raise FileNotFoundError("Не найден скрипт нативного OSC: desktop/mpv_osc.lua")


def _format_channels(ch: int | None) -> str:
    if not ch:
        return ""
    return {1: "1.0", 2: "2.0", 6: "5.1", 8: "7.1"}.get(ch, f"{ch}ch")


class MpvController(QObject):
    """Управляет процессом mpv, встроенным в дочерний HWND окна Qt через --wid."""

    positionChanged = Signal(float)
    durationChanged = Signal(float)
    pauseChanged = Signal(bool)
    bufferingChanged = Signal(bool)
    cacheRangesChanged = Signal(list)
    tracksChanged = Signal(list, list)  # audio_tracks, sub_tracks
    chaptersChanged = Signal(list)
    eofReached = Signal()
    fileLoaded = Signal()
    playbackRestarted = Signal()
    hwdecChanged = Signal(str)
    speedChanged = Signal(float)
    volumeChanged = Signal(float, bool)
    errorOccurred = Signal(str)
    clientMessage = Signal(list)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._proc: subprocess.Popen[bytes] | None = None
        self._pipe_path: str = ""
        self._pipe_file = None
        self._out_queue: queue.Queue[bytes | None] = queue.Queue()
        self._write_lock = threading.Lock()
        self._reader_thread: threading.Thread | None = None
        self._running = False
        self._req_id = 0
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}

        # Состояние
        self.position: float = 0.0
        self.duration: float = 0.0
        self.paused: bool = False
        self.volume: float = 100.0
        self.muted: bool = False
        self.speed: float = 1.0
        self.hwdec: str = ""
        self.audio_tracks: list[dict[str, Any]] = []
        self.sub_tracks: list[dict[str, Any]] = []
        self.chapters: list[dict[str, Any]] = []
        self.cache_ranges: list[tuple[float, float]] = []
        self._current_url: str = ""
        self._loudnorm_enabled: bool = False

        # Адаптивная перемотка (exact vs keyframes на медленных файлах)
        self._seek_probe_started_at: float | None = None
        self._seek_probe_done: bool = False
        self._slow_exact_seek: bool = False

    def is_running(self) -> bool:
        return self._running and self._proc is not None and self._proc.poll() is None

    def start(self, hwnd: int, native_osc: bool = True, hdr_enabled: bool = False) -> None:
        if self.is_running():
            return

        mpv_exe = find_mpv_executable()
        # Критично для Windows: беззнаковый 32-битный HWND, иначе mpv открывает отдельное окно
        wid = int(hwnd) & 0xFFFFFFFF
        self._pipe_path = rf"\\.\pipe\tvp_mpv_{os.getpid()}_{uuid.uuid4().hex[:8]}"

        args = [
            str(mpv_exe),
            "--no-config",
            "--idle=yes",
            "--force-window=yes",
            f"--wid={wid}",
            "--osc=no",
            "--osd-bar=no",
            "--osd-level=1" if native_osc else "--osd-level=0",
            "--osd-font=Segoe UI",
            "--osd-font-size=28",
            "--input-default-bindings=no",
            "--input-media-keys=no",
            "--keep-open=always",
            "--hwdec=auto-safe",
            "--vo=gpu-next" if hdr_enabled else "--vo=gpu",
            "--gpu-context=d3d11",
        ]
        if hdr_enabled:
            args.append("--target-colorspace-hint=yes")
        args.extend([
            "--cache=yes",
            "--demuxer-max-bytes=150MiB",
            "--demuxer-max-back-bytes=50MiB",
            "--demuxer-readahead-secs=20",
            "--cache-pause-initial=yes",
            "--cache-pause-wait=0.5",
            "--sub-auto=fuzzy",
            "--alang=rus,ru,eng,en,jpn,ja",
            "--slang=rus,ru,eng,en",
            "--sub-pos=90",
            "--volume=100",
            f"--input-ipc-server={self._pipe_path}",
        ])
        if native_osc:
            osc_script = find_osc_script()
            args.append(f"--script={osc_script}")
        else:
            args.append("--input-vo-keyboard=no")
            args.append("--input-cursor-passthrough=yes")

        creationflags = 0
        if os.name == "nt":
            creationflags = subprocess.CREATE_NO_WINDOW

        logger.info("Запуск встроенного mpv: %s (wid=%d, hdr=%s)", mpv_exe, wid, hdr_enabled)
        self._proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        self._running = True

        # Подключаемся к Named Pipe с короткими ретраями (до 6 сек)
        pipe_file = None
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                if hdr_enabled:
                    logger.warning(
                        "mpv с --vo=gpu-next завершился (код %s), выполняем откат на --vo=gpu",
                        self._proc.returncode,
                    )
                    self._running = False
                    self._proc = None
                    return self.start(hwnd, native_osc=native_osc, hdr_enabled=False)
                raise RuntimeError(f"mpv завершился преждевременно (код {self._proc.returncode})")
            try:
                pipe_file = open(self._pipe_path, "r+b", buffering=0)
                break
            except OSError:
                time.sleep(0.05)

        if pipe_file is None:
            self.stop()
            raise RuntimeError("Не удалось подключиться к IPC-каналу mpv")

        # Очищаем очередь команд и запускаем единый I/O-поток (чтение через PeekNamedPipe + запись),
        # чтобы синхронный Windows Named Pipe никогда не попадал в deadlock между ReadFile и WriteFile.
        while not self._out_queue.empty():
            try:
                self._out_queue.get_nowait()
            except queue.Empty:
                break
        self._pipe_file = pipe_file
        self._reader_thread = threading.Thread(target=self._io_loop, name="mpv_ipc_io", daemon=True)
        self._reader_thread.start()

        # Подписываемся на свойства mpv
        observed = [
            "time-pos",
            "duration",
            "pause",
            "paused-for-cache",
            "eof-reached",
            "demuxer-cache-state",
            "track-list",
            "chapter-list",
            "volume",
            "mute",
            "speed",
            "hwdec-current",
        ]
        for idx, prop in enumerate(observed, start=1):
            self._send_async(["observe_property", idx, prop])

    def stop(self) -> None:
        self._running = False
        try:
            self._out_queue.put((json.dumps({"command": ["quit"]}, ensure_ascii=False) + "\n").encode("utf-8"))
            self._out_queue.put(None)
        except Exception:
            pass
        if self._reader_thread is not None and self._reader_thread.is_alive():
            self._reader_thread.join(timeout=1.5)
        self._reader_thread = None
        if self._pipe_file is not None:
            try:
                self._pipe_file.close()
            except Exception:
                pass
            self._pipe_file = None
        if self._proc is not None:
            try:
                self._proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None

    def _send_async(self, command: list[Any]) -> None:
        if not self._running or not self._pipe_file:
            return
        payload = (json.dumps({"command": command}, ensure_ascii=False) + "\n").encode("utf-8")
        self._out_queue.put(payload)

    def _request(self, command: list[Any], timeout: float = 3.0) -> Any:
        if not self._running or not self._pipe_file:
            return None
        with self._write_lock:
            self._req_id += 1
            rid = self._req_id
            ev = threading.Event()
            holder: dict[str, Any] = {}
            self._pending[rid] = (ev, holder)
        payload = (json.dumps({"command": command, "request_id": rid}, ensure_ascii=False) + "\n").encode("utf-8")
        self._out_queue.put(payload)

        if ev.wait(timeout=timeout):
            return holder.get("data")
        self._pending.pop(rid, None)
        return None

    def get_property(self, name: str, timeout: float = 2.0) -> Any:
        return self._request(["get_property", name], timeout=timeout)

    def get_version(self) -> str:
        val = self.get_property("mpv-version", timeout=3.0)
        return str(val or "")

    def _peek_pipe_avail(self, fd: int) -> int:
        if os.name != "nt":
            return 0
        import msvcrt
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
        avail = wintypes.DWORD(0)
        ok = ctypes.windll.kernel32.PeekNamedPipe(
            handle, None, 0, None, ctypes.byref(avail), None
        )
        if not ok:
            return -1
        return int(avail.value)

    def _io_loop(self) -> None:
        buf = bytearray()
        pipe = self._pipe_file
        if pipe is None:
            return
        fd = pipe.fileno()
        while self._running:
            # 1. Отправляем все накопленные исходящие команды
            did_work = False
            while True:
                try:
                    payload = self._out_queue.get_nowait()
                except queue.Empty:
                    break
                if payload is None:
                    return
                try:
                    pipe.write(payload)
                    did_work = True
                except OSError:
                    return

            # 2. Неблокирующе проверяем доступные байты в Named Pipe
            try:
                avail = self._peek_pipe_avail(fd)
            except Exception:
                return
            if avail < 0:
                return
            if avail > 0:
                did_work = True
                try:
                    chunk = os.read(fd, min(avail, 65536))
                except OSError:
                    return
                if not chunk:
                    return
                buf.extend(chunk)
                while b"\n" in buf:
                    nl_idx = buf.index(b"\n")
                    line_bytes = bytes(buf[:nl_idx])
                    del buf[: nl_idx + 1]
                    line = line_bytes.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                        self._handle_message(msg)
                    except Exception as exc:
                        logger.debug("Ошибка разбора ответа mpv: %s", exc)

            if not did_work:
                time.sleep(0.008)

    def _handle_message(self, msg: dict[str, Any]) -> None:
        rid = msg.get("request_id")
        if rid is not None and rid in self._pending:
            ev, holder = self._pending.pop(rid)
            holder["data"] = msg.get("data")
            holder["error"] = msg.get("error")
            ev.set()
            return

        event = msg.get("event")
        if event == "property-change":
            name = msg.get("name")
            data = msg.get("data")
            self._handle_property(name, data)
        elif event == "file-loaded":
            self._seek_probe_started_at = None
            self._seek_probe_done = False
            self._slow_exact_seek = False
            self.fileLoaded.emit()
        elif event == "playback-restart":
            if self._seek_probe_started_at is not None and not self._seek_probe_done:
                elapsed = time.monotonic() - self._seek_probe_started_at
                self._seek_probe_done = True
                self._seek_probe_started_at = None
                self._slow_exact_seek = elapsed > 0.55
                logger.info("Замер точной перемотки: %.3f с (slow=%s)", elapsed, self._slow_exact_seek)
            self.playbackRestarted.emit()
        elif event == "end-file":
            reason = msg.get("reason")
            if reason == "error":
                err = msg.get("file_error") or "Ошибка воспроизведения файла"
                self.errorOccurred.emit(str(err))
        elif event == "client-message":
            self.clientMessage.emit(list(msg.get("args") or []))

    def _handle_property(self, name: str | None, data: Any) -> None:
        if name == "time-pos" and data is not None:
            self.position = float(data)
            self.positionChanged.emit(self.position)
        elif name == "duration" and data is not None:
            self.duration = float(data)
            self.durationChanged.emit(self.duration)
        elif name == "pause" and data is not None:
            self.paused = bool(data)
            self.pauseChanged.emit(self.paused)
        elif name == "paused-for-cache" and data is not None:
            self.bufferingChanged.emit(bool(data))
        elif name == "eof-reached" and data is True:
            self.eofReached.emit()
        elif name == "volume" and data is not None:
            self.volume = float(data)
            self.volumeChanged.emit(self.volume, self.muted)
        elif name == "mute" and data is not None:
            self.muted = bool(data)
            self.volumeChanged.emit(self.volume, self.muted)
        elif name == "speed" and data is not None:
            self.speed = float(data)
            self.speedChanged.emit(self.speed)
        elif name == "hwdec-current":
            self.hwdec = str(data or "")
            self.hwdecChanged.emit(self.hwdec)
        elif name == "demuxer-cache-state" and isinstance(data, dict):
            ranges = data.get("seekable-ranges") or []
            out: list[tuple[float, float]] = []
            for r in ranges:
                if isinstance(r, dict) and "start" in r and "end" in r:
                    out.append((float(r["start"]), float(r["end"])))
            self.cache_ranges = out
            self.cacheRangesChanged.emit(out)
        elif name == "track-list" and isinstance(data, list):
            self._parse_tracks(data)
        elif name == "chapter-list" and isinstance(data, list):
            self._parse_chapters(data)

    def _parse_tracks(self, raw_tracks: list[dict[str, Any]]) -> None:
        audio: list[dict[str, Any]] = []
        subs: list[dict[str, Any]] = []
        a_num = 0
        s_num = 0

        for tr in raw_tracks:
            if not isinstance(tr, dict):
                continue
            t_type = tr.get("type")
            if t_type == "video":
                continue
            tid = int(tr.get("id", 0))
            lang = tr.get("lang") or None
            title = (tr.get("title") or "").strip() or None
            codec = (tr.get("codec") or "").strip().lower() or None
            forced = bool(tr.get("forced", False))
            selected = bool(tr.get("selected", False))
            external = bool(tr.get("external", False))

            if t_type == "audio":
                a_num += 1
                ch = _format_channels(tr.get("demux-channel-count"))
                meta = " ".join(p for p in ((codec or "").upper(), ch) if p)
                lang_ru = lang_display_ru(lang)
                if title:
                    label = f"{a_num}. {lang_ru} — {title}" + (f" ({meta})" if meta else "")
                else:
                    label = f"{a_num}. {lang_ru}" + (f" ({meta})" if meta else "")
                audio.append(
                    {
                        "id": tid,
                        "lang": lang,
                        "title": title,
                        "codec": codec,
                        "forced": forced,
                        "selected": selected,
                        "external": external,
                        "label": label,
                    }
                )
            elif t_type == "sub":
                s_num += 1
                lang_ru = lang_display_ru(lang)
                f_tag = " [Forced]" if forced else ""
                e_tag = " [Внешние]" if external else ""
                c_tag = f" ({codec.upper()})" if codec else ""
                if title:
                    label = f"{s_num}. {lang_ru} — {title}{f_tag}{e_tag}{c_tag}"
                else:
                    label = f"{s_num}. {lang_ru}{f_tag}{e_tag}{c_tag}"
                subs.append(
                    {
                        "id": tid,
                        "lang": lang,
                        "title": title,
                        "codec": codec,
                        "forced": forced,
                        "selected": selected,
                        "external": external,
                        "label": label,
                    }
                )

        self.audio_tracks = audio
        self.sub_tracks = subs
        self.tracksChanged.emit(audio, subs)

    def _parse_chapters(self, raw_chapters: list[dict[str, Any]]) -> None:
        parsed: list[dict[str, Any]] = []
        total = len(raw_chapters)
        for idx, ch in enumerate(raw_chapters):
            if not isinstance(ch, dict):
                continue
            start = float(ch.get("time", 0.0) or 0.0)
            if idx + 1 < total and isinstance(raw_chapters[idx + 1], dict):
                end = float(raw_chapters[idx + 1].get("time", start) or start)
            else:
                end = self.duration if self.duration > start else start
            raw_title = (ch.get("title") or "").strip()
            has_real_title = bool(raw_title and raw_title != MPV_UNNAMED)
            display_title = raw_title if has_real_title else f"Сегмент {idx + 1}"
            kind = skip_kind(raw_title) if has_real_title else None
            parsed.append(
                {
                    "index": idx,
                    "start": round(max(0.0, start), 3),
                    "end": round(max(start, end), 3),
                    "title": display_title,
                    "raw_title": raw_title if has_real_title else None,
                    "skip_type": kind,
                    "skip_label": skip_label(kind),
                    "source": "container",
                }
            )
        self.chapters = parsed
        self.chaptersChanged.emit(parsed)

    # --- Команды управления ---

    def load_url(self, url: str, start_sec: float = 0.0) -> None:
        start = max(0.0, float(start_sec or 0.0))
        self._current_url = str(url or "")
        self.position = 0.0
        self.duration = 0.0
        self.audio_tracks = []
        self.sub_tracks = []
        self.chapters = []
        self.cache_ranges = []
        # Сбрасываем сдвиг субтитров между файлами (mpv сохраняет sub-delay глобально)
        self._send_async(["set_property", "sub-delay", 0.0])
        if start > 0.0:
            # File-local опция loadfile (mpv 0.38+): не утекает на следующую серию
            self._send_async(["loadfile", url, "replace", -1, {"start": f"{start:.2f}"}])
        else:
            self._send_async(["loadfile", url, "replace"])
        self._send_async(["set_property", "pause", False])

    def stop_playback(self) -> None:
        self._current_url = ""
        self.position = 0.0
        self.duration = 0.0
        self.cache_ranges = []
        self._send_async(["stop"])

    def _is_sec_cached(self, sec: float) -> bool:
        for s, e in self.cache_ranges:
            if s - 0.5 <= sec <= e + 0.5:
                return True
        return False

    def set_pause(self, paused: bool) -> None:
        self._send_async(["set_property", "pause", bool(paused)])

    def toggle_pause(self) -> None:
        self._send_async(["cycle", "pause"])

    def seek(self, target_sec: float, preview: bool = False) -> None:
        sec = max(0.0, float(target_sec))
        if self.duration > 0:
            sec = min(self.duration, sec)
        if preview and self._slow_exact_seek:
            mode = "absolute+keyframes"
        else:
            mode = "absolute+exact"
            is_http = self._current_url.startswith("http://127.0.0.1") or self._current_url.startswith("http://localhost")
            can_probe = (not is_http) or self._is_sec_cached(sec)
            if not self._seek_probe_done and not preview and self.duration > 5 and can_probe:
                self._seek_probe_started_at = time.monotonic()
        self._send_async(["seek", sec, mode])

    def frame_step(self, delta: int) -> None:
        self._send_async(["frame-step" if delta >= 0 else "frame-back-step"])

    def set_audio(self, aid: int) -> None:
        self._send_async(["set_property", "aid", int(aid)])

    def set_subtitle(self, sid: int | str) -> None:
        if sid is None or sid == "no":
            self._send_async(["set_property", "sid", "no"])
        else:
            self._send_async(["set_property", "sid", int(sid)])

    def add_subtitle(self, path: str, title: str = "", select: bool = True) -> None:
        flag = "select" if select else "auto"
        if title:
            self._send_async(["sub-add", path, flag, title])
        else:
            self._send_async(["sub-add", path, flag])

    def add_audio(self, path_or_url: str, title: str = "", select: bool = False) -> None:
        flag = "select" if select else "auto"
        if title:
            self._send_async(["audio-add", path_or_url, flag, title])
        else:
            self._send_async(["audio-add", path_or_url, flag])

    def set_volume(self, volume: float) -> None:
        vol = max(0.0, min(130.0, float(volume)))
        self._send_async(["set_property", "volume", vol])
        if vol > 0 and self.muted:
            self._send_async(["set_property", "mute", False])

    def set_mute(self, muted: bool) -> None:
        self._send_async(["set_property", "mute", bool(muted)])

    def set_speed(self, speed: float) -> None:
        self._send_async(["set_property", "speed", max(0.25, min(4.0, float(speed)))])

    def set_sub_pos(self, pos: int) -> None:
        self._send_async(["set_property", "sub-pos", int(pos)])

    def set_sub_delay(self, delay_sec: float) -> None:
        self._send_async(["set_property", "sub-delay", round(float(delay_sec), 2)])

    def set_loudnorm(self, enabled: bool) -> None:
        self._loudnorm_enabled = bool(enabled)
        if self._loudnorm_enabled:
            self._send_async(["af", "add", "@tvpnorm:lavfi=[dynaudnorm=f=250:g=15:p=0.9]"])
        else:
            self._send_async(["af", "remove", "@tvpnorm"])

    def is_loudnorm_enabled(self) -> bool:
        return self._loudnorm_enabled

    def screenshot_to_file(self, path: str, wait: bool = False, timeout: float = 1.5) -> bool:
        if wait:
            if not self._running or not self._pipe_file:
                return False
            self._request(["screenshot-to-file", str(path), "video"], timeout=timeout)
            return Path(path).is_file()
        self._send_async(["screenshot-to-file", str(path), "video"])
        return True

    def send_osc_state(self, payload: dict[str, Any]) -> None:
        """Передаёт актуальное состояние плеера/торрента в desktop/mpv_osc.lua."""
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self._send_async(["script-message", "tvp-state", raw])

    def show_osd_text(self, text: str, duration_ms: int = 1200) -> None:
        """Показывает нативное OSD-сообщение внутри mpv."""
        self._send_async(["show-text", str(text), int(duration_ms)])

    def ping_osc(self, tag: str = "ok") -> None:
        """Отправляет тестовый ping в Lua-скрипт нативного OSC."""
        self._send_async(["script-message", "tvp-ping", str(tag)])

    def send_osc_mouse(self, kind: str, nx: float = 0.0, ny: float = 0.0, arg: str = "") -> None:
        """Пробрасывает события мыши из родительского Qt-окна в desktop/mpv_osc.lua."""
        cmd: list[Any] = ["script-message", "tvp-mouse", str(kind), f"{float(nx):.6f}", f"{float(ny):.6f}"]
        if arg:
            cmd.append(str(arg))
        self._send_async(cmd)

    def send_osc_command(self, action: str) -> None:
        """Отправляет управляющую команду UI в desktop/mpv_osc.lua."""
        self._send_async(["script-message", "tvp-cmd", str(action)])
