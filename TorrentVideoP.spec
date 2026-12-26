# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_dynamic_libs

binaries = []
binaries += collect_dynamic_libs('libtorrent')


a = Analysis(
    ['C:/Users/xDeadOS/dev/AI/TorrentVideoP/desktop_app.py'],
    pathex=[],
    binaries=binaries,
    datas=[('C:/Users/xDeadOS/dev/AI/TorrentVideoP/vendor/mpv', 'vendor/mpv'), ('C:/Users/xDeadOS/dev/AI/TorrentVideoP/assets', 'assets'), ('C:/Users/xDeadOS/dev/AI/TorrentVideoP/desktop/mpv_osc.lua', 'desktop')],
    hiddenimports=['libtorrent', 'PySide6.QtSvg', 'PySide6.QtNetwork'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'unittest'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='TorrentVideoP',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['C:/Users/xDeadOS/dev/AI/TorrentVideoP/assets/icon.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='TorrentVideoP',
)
