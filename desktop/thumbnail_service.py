"""Генератор миниатюр на таймлайне для локальных файлов и уже скачанных участков торрента."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from PySide6.QtCore import QObject, Signal


def find_ffmpeg_executable() -> Path | None:
    """Ищет ffmpeg в PATH или стандартном каталоге Chocolatey."""
    found = shutil.which("ffmpeg")
    if found:
        return Path(found)
    choco = Path(r"C:\ProgramData\chocolatey\bin\ffmpeg.exe")
    if choco.is_file():
        return choco
    return None


def is_time_in_downloaded_ranges(
    sec: float,
    duration: float,
    ranges: list[list[float]] | None,
    is_local: bool,
) -> bool:
    """Проверяет, можно ли извлечь миниатюру без запуска лишней сетевой загрузки."""
    if duration <= 0:
        return False
    if is_local:
        return 0.0 <= sec <= duration
    if not ranges:
        return False
    ratio = max(0.0, min(1.0, float(sec) / float(duration)))
    tol = 0.002
    for item in ranges:
        if not item or len(item) < 2:
            continue
        start_r, end_r = float(item[0]), float(item[1])
        if (start_r - tol) <= ratio <= (end_r + tol):
            return True
    return False


class ThumbnailService(QObject):
    """Асинхронное извлечение превью-кадров через ffmpeg с кэшированием на диске."""

    thumbnailReady = Signal(str, int, str)  # source_key, bucket_sec, image_path

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._ffmpeg = find_ffmpeg_executable()
        self._cache_dir = Path(tempfile.gettempdir()) / "playtorr_thumbs"
        self._cache: dict[tuple[str, int], str] = {}
        self._lock = threading.Lock()
        self._busy = False
        self._active_source_key = ""

    def bucket_for(self, target_sec: float, duration: float) -> int:
        step = max(2, min(10, int(duration / 120) or 2))
        return max(0, int(float(target_sec) // step) * step)

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()
            self._active_source_key = ""
        if self._cache_dir.is_dir():
            shutil.rmtree(self._cache_dir, ignore_errors=True)

    def request_thumbnail(
        self,
        source_key: str,
        media_source: str,
        target_sec: float,
        duration: float,
        ranges: list[list[float]] | None,
        is_local: bool,
    ) -> str | None:
        """Возвращает готовый путь к .jpg или запускает фоновую генерацию для скачанного участка."""
        if not self._ffmpeg or not source_key or not media_source or duration <= 0:
            return None
        if not is_time_in_downloaded_ranges(target_sec, duration, ranges, is_local):
            return None

        bucket_sec = self.bucket_for(target_sec, duration)
        cache_key = (source_key, bucket_sec)
        with self._lock:
            if self._active_source_key != source_key:
                self._cache.clear()
                self._active_source_key = source_key
            existing = self._cache.get(cache_key)
            if existing and Path(existing).is_file():
                return existing
            if self._busy:
                return None
            self._busy = True

        self._cache_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha1(source_key.encode("utf-8", errors="ignore")).hexdigest()[:12]
        out_path = self._cache_dir / f"{digest}_{bucket_sec}.jpg"
        ffmpeg_exe = str(self._ffmpeg)

        def _worker() -> None:
            ok = False
            try:
                cmd = [
                    ffmpeg_exe,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-ss",
                    str(bucket_sec),
                    "-i",
                    media_source,
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=208:-2",
                    "-q:v",
                    "5",
                    "-y",
                    str(out_path),
                ]
                creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=4.0,
                    creationflags=creationflags,
                    check=False,
                )
                ok = proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0
            except Exception:
                ok = False
            finally:
                with self._lock:
                    self._busy = False
                    if ok and self._active_source_key == source_key:
                        self._cache[cache_key] = str(out_path)
            if ok:
                self.thumbnailReady.emit(source_key, bucket_sec, str(out_path))

        threading.Thread(target=_worker, name="playtorr_thumb", daemon=True).start()
        return None
