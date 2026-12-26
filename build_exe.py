"""Сборка автономного Windows-приложения dist/TorrentVideoP/TorrentVideoP.exe."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
VENDOR_MPV_DIR = PROJECT_ROOT / "vendor" / "mpv"
ICON_PATH = PROJECT_ROOT / "assets" / "icon.ico"
CHOCO_MPV_DIR = Path(r"C:\ProgramData\chocolatey\lib\mpvio.install\tools")


def prepare_vendor_mpv() -> None:
    VENDOR_MPV_DIR.mkdir(parents=True, exist_ok=True)
    dst_mpv = VENDOR_MPV_DIR / "mpv.exe"
    if not dst_mpv.is_file():
        src_mpv = CHOCO_MPV_DIR / "mpv.exe"
        if not src_mpv.is_file():
            found = shutil.which("mpv")
            if not found:
                raise FileNotFoundError("Не найден mpv.exe для упаковки в сборку")
            src_mpv = Path(found)
        print(f"Копируем {src_mpv} -> {dst_mpv}")
        shutil.copy2(src_mpv, dst_mpv)

    src_d3d = CHOCO_MPV_DIR / "d3dcompiler_43.dll"
    dst_d3d = VENDOR_MPV_DIR / "d3dcompiler_43.dll"
    if src_d3d.is_file() and not dst_d3d.is_file():
        print(f"Копируем {src_d3d} -> {dst_d3d}")
        shutil.copy2(src_d3d, dst_d3d)


def prepare_icon() -> None:
    if not ICON_PATH.is_file():
        subprocess.run([sys.executable, str(PROJECT_ROOT / "scripts" / "make_icon.py")], check=True)


def _stop_running_dist_processes() -> None:
    """Мягко закрывает запущенный TorrentVideoP.exe и его mpv.exe из dist/ перед пересборкой."""
    dist_dir = str((PROJECT_ROOT / "dist" / "TorrentVideoP").resolve()).replace("'", "''")
    ps_script = (
        f"$dir = '{dist_dir}'; "
        "$procs = Get-CimInstance Win32_Process | Where-Object { "
        "  $_.ExecutablePath -and $_.ExecutablePath.StartsWith($dir, [System.StringComparison]::OrdinalIgnoreCase) "
        "}; "
        "foreach ($p in $procs) { "
        "  if ($p.Name -eq 'TorrentVideoP.exe') { "
        "    $gp = Get-Process -Id $p.ProcessId -ErrorAction SilentlyContinue; "
        "    if ($gp) { $null = $gp.CloseMainWindow(); Start-Sleep -Milliseconds 600; } "
        "  } "
        "} "
        "$left = Get-CimInstance Win32_Process | Where-Object { "
        "  $_.ExecutablePath -and $_.ExecutablePath.StartsWith($dir, [System.StringComparison]::OrdinalIgnoreCase) "
        "}; "
        "foreach ($p in $left) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue; } "
        "if ($left) { Start-Sleep -Milliseconds 400; }"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        check=False,
    )


def run_pyinstaller() -> Path:
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--name", "TorrentVideoP",
        "--onedir",
        "--noconsole",
        "--noconfirm",
        "--icon", str(ICON_PATH),
        "--add-data", f"{VENDOR_MPV_DIR};vendor/mpv",
        "--add-data", f"{PROJECT_ROOT / 'assets'};assets",
        "--add-data", f"{PROJECT_ROOT / 'desktop' / 'mpv_osc.lua'};desktop",
        "--collect-binaries", "libtorrent",
        "--hidden-import", "libtorrent",
        "--hidden-import", "PySide6.QtSvg",
        "--hidden-import", "PySide6.QtNetwork",
        "--exclude-module", "tkinter",
        "--exclude-module", "unittest",
        str(PROJECT_ROOT / "desktop_app.py"),
    ]
    print("Запуск PyInstaller:", " ".join(cmd))
    subprocess.run(cmd, cwd=str(PROJECT_ROOT), check=True)
    exe_path = PROJECT_ROOT / "dist" / "TorrentVideoP" / "TorrentVideoP.exe"
    if not exe_path.is_file():
        raise RuntimeError(f"Ожидаемый файл не создан: {exe_path}")
    return exe_path


def _preserve_user_dirs(dist_app_dir: Path, backup_dir: Path) -> list[str]:
    """Переносит пользовательские папки data и downloads из dist перед очисткой PyInstaller."""
    preserved: list[str] = []
    for name in ("data", "downloads"):
        src = dist_app_dir / name
        if src.exists():
            backup_dir.mkdir(parents=True, exist_ok=True)
            dst = backup_dir / name
            if dst.exists():
                shutil.rmtree(dst)
            shutil.move(str(src), str(dst))
            preserved.append(name)
    return preserved


def _restore_user_dirs(dist_app_dir: Path, backup_dir: Path, preserved: list[str]) -> None:
    """Возвращает сохранённые папки data и downloads обратно в собранный каталог."""
    dist_app_dir.mkdir(parents=True, exist_ok=True)
    for name in preserved:
        src = backup_dir / name
        dst = dist_app_dir / name
        if src.exists():
            if dst.exists():
                shutil.rmtree(dst)
            shutil.move(str(src), str(dst))
    if backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)


def main() -> int:
    _stop_running_dist_processes()
    prepare_vendor_mpv()
    prepare_icon()
    dist_app_dir = PROJECT_ROOT / "dist" / "TorrentVideoP"
    backup_dir = PROJECT_ROOT / "dist" / ".user_backup_tmp"
    preserved = _preserve_user_dirs(dist_app_dir, backup_dir)
    try:
        exe_path = run_pyinstaller()
    finally:
        _restore_user_dirs(dist_app_dir, backup_dir, preserved)
    size_mb = exe_path.stat().st_size / (1024 * 1024)
    print(f"\nСборка успешно завершена: {exe_path} ({size_mb:.1f} МБ)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
