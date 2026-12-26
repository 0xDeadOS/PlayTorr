# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import collect_dynamic_libs

ROOT = Path(SPECPATH).resolve()

binaries = []
binaries += collect_dynamic_libs('libtorrent')

a = Analysis(
    [str(ROOT / 'desktop_app.py')],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=[
        (str(ROOT / 'vendor' / 'mpv'), 'vendor/mpv'),
        (str(ROOT / 'assets'), 'assets'),
        (str(ROOT / 'desktop' / 'mpv_osc.lua'), 'desktop'),
    ],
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
    icon=[str(ROOT / 'assets' / 'icon.ico')],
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
