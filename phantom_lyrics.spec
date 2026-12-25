# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for Phantom Lyrics
====================================
Build a standalone Windows .exe with:

    pip install pyinstaller
    pyinstaller phantom_lyrics.spec

The resulting executable is in dist/PhantomLyrics/ (folder mode, recommended
for PySide6 — onefile mode has slower startup and occasional plugin issues).

Run it directly:

    dist/PhantomLyrics/PhantomLyrics.exe
"""

import os
import sys
from PyInstaller.utils.hooks import collect_submodules

# PySide6 has many Qt plugins (platforms, styles, image formats) that must
# be collected explicitly so the packaged app can create a QApplication.
hiddenimports = ["websockets"]
if sys.platform != "win32":
    hiddenimports += collect_submodules("pynput")

datas = [("notes.ico", ".")]   # Bundle the tray icon with the exe
binaries = []

a = Analysis(
    ["phantom_lyrics.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Only exclude truly safe, heavy modules we know aren't needed.
        # Many stdlib modules have non-obvious dependencies (e.g. websockets
        # → importlib.metadata → email; shiboken6 → argparse), so be conservative.
        "tkinter",
        "unittest",
        "pydoc",
        "pdb",
        # Its keyboard hook looks like a keylogger to antivirus. Windows uses
        # RegisterHotKey, but an old venv may still have pynput installed.
        *(["pynput"] if sys.platform == "win32" else []),
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

# Shown in the exe's Properties > Details. CI sets the version from the release tag.
version_info = None
if sys.platform == "win32":
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo, StringFileInfo, StringStruct, StringTable,
        VarFileInfo, VarStruct, VSVersionInfo,
    )

    version = os.environ.get("PHANTOM_LYRICS_VERSION", "0.0.0")
    numbers = (*map(int, version.split(".")), 0)
    version_info = VSVersionInfo(
        ffi=FixedFileInfo(filevers=numbers, prodvers=numbers),
        kids=[
            StringFileInfo([StringTable("040904B0", [
                StringStruct("CompanyName", "Anngiie"),
                StringStruct("FileDescription", "Phantom Lyrics"),
                StringStruct("FileVersion", version),
                StringStruct("OriginalFilename", "PhantomLyrics.exe"),
                StringStruct("ProductName", "Phantom Lyrics"),
                StringStruct("ProductVersion", version),
            ])]),
            VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
        ],
    )

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PhantomLyrics",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,              # UPX-packed files trigger antivirus false positives
    console=False,          # No terminal window — tray icon is the UI
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="notes.ico",          # Custom app icon (music note)
    version=version_info,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="PhantomLyrics",
)
