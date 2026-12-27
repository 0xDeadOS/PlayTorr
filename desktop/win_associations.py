"""Регистрация и удаление системных ассоциаций Windows (.torrent и magnet:) в HKCU."""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

PROG_ID = "PlayTorr.TorrentFile"
CLASSES_ROOT = r"Software\Classes"


def get_launch_command() -> str:
    """Формирует командную строку запуска приложения для ассоциаций Windows."""
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" "%1"'
    entry = Path(__file__).resolve().parent.parent / "desktop_app.py"
    return f'"{Path(sys.executable).resolve()}" "{entry.resolve()}" "%1"'


def get_icon_location() -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}",0'
    ico = Path(__file__).resolve().parent.parent / "assets" / "icon.ico"
    return str(ico.resolve())


def _notify_shell() -> None:
    if os.name == "nt":
        try:
            ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
        except Exception:
            pass


def register_file_associations(
    launch_cmd: str | None = None,
    reg_root: int | None = None,
) -> None:
    """Регистрирует .torrent и magnet: в HKCU\\Software\\Classes (без прав администратора)."""
    import winreg

    root = winreg.HKEY_CURRENT_USER if reg_root is None else reg_root
    cmd = launch_cmd or get_launch_command()
    icon = get_icon_location()

    # 1. .torrent -> PlayTorr.TorrentFile
    with winreg.CreateKey(root, rf"{CLASSES_ROOT}\.torrent") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, PROG_ID)

    # 2. PlayTorr.TorrentFile
    with winreg.CreateKey(root, rf"{CLASSES_ROOT}\{PROG_ID}") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "PlayTorr Torrent File")
    with winreg.CreateKey(root, rf"{CLASSES_ROOT}\{PROG_ID}\DefaultIcon") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, icon)
    with winreg.CreateKey(root, rf"{CLASSES_ROOT}\{PROG_ID}\shell\open\command") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, cmd)

    # 3. magnet: URL Protocol
    with winreg.CreateKey(root, rf"{CLASSES_ROOT}\magnet") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "URL:Magnet Protocol")
        winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
    with winreg.CreateKey(root, rf"{CLASSES_ROOT}\magnet\DefaultIcon") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, icon)
    with winreg.CreateKey(root, rf"{CLASSES_ROOT}\magnet\shell\open\command") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, cmd)

    _notify_shell()


def _delete_tree(winreg_mod, root: int, subkey: str) -> None:
    try:
        with winreg_mod.OpenKey(root, subkey, 0, winreg_mod.KEY_READ | winreg_mod.KEY_WRITE) as k:
            children: list[str] = []
            idx = 0
            while True:
                try:
                    children.append(winreg_mod.EnumKey(k, idx))
                    idx += 1
                except OSError:
                    break
        for child in children:
            _delete_tree(winreg_mod, root, rf"{subkey}\{child}")
        winreg_mod.DeleteKey(root, subkey)
    except OSError:
        return


def unregister_file_associations(reg_root: int | None = None) -> None:
    """Удаляет ассоциации .torrent и magnet:, только если они указывают на PlayTorr."""
    import winreg

    root = winreg.HKEY_CURRENT_USER if reg_root is None else reg_root

    # .torrent
    try:
        with winreg.OpenKey(root, rf"{CLASSES_ROOT}\.torrent", 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, "")
        if val == PROG_ID:
            winreg.DeleteKey(root, rf"{CLASSES_ROOT}\.torrent")
    except OSError:
        pass

    # PlayTorr.TorrentFile
    _delete_tree(winreg, root, rf"{CLASSES_ROOT}\{PROG_ID}")

    # magnet\shell\open\command
    try:
        with winreg.OpenKey(root, rf"{CLASSES_ROOT}\magnet\shell\open\command", 0, winreg.KEY_READ) as k:
            cmd_val, _ = winreg.QueryValueEx(k, "")
        cmd_lower = str(cmd_val).lower()
        if "playtorr" in cmd_lower or "desktop_app.py" in cmd_lower:
            _delete_tree(winreg, root, rf"{CLASSES_ROOT}\magnet\shell\open\command")
    except OSError:
        pass

    _notify_shell()


def are_associations_registered(reg_root: int | None = None) -> bool:
    """Проверяет, зарегистрирован ли PlayTorr для .torrent в HKCU."""
    if os.name != "nt" and reg_root is None:
        return False
    try:
        import winreg

        root = winreg.HKEY_CURRENT_USER if reg_root is None else reg_root
        with winreg.OpenKey(root, rf"{CLASSES_ROOT}\.torrent", 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, "")
        return val == PROG_ID
    except OSError:
        return False
