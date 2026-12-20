# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for rigtop — Windows standalone bundle."""

from PyInstaller.utils.hooks import collect_data_files

datas = collect_data_files("reverse_geocoder")
datas += collect_data_files("textual")

a = Analysis(
    ["rigtop/__main__.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=["winpty"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # rigtop/zones.py reads reverse_geocoder's CSV directly (collect_data_files above puts it
    # in the bundle) and never imports the package or scipy. These excludes keep scipy out
    # of the build if something else pulls it in; they can go once a frozen build confirms
    # nothing does.
    excludes=[
        "scipy.fft",
        "scipy.linalg",
        "scipy.integrate",
        "scipy.interpolate",
        "scipy.io",
        "scipy.optimize",
        "scipy.signal",
        "scipy.stats",
        "scipy.ndimage",
        "scipy.odr",
        "scipy.sparse.linalg",
        "matplotlib",
        "pandas",
        "IPython",
        "PIL",
        "tkinter",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="rigtop",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,   # TUI + CLI both need a console window
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="rigtop",
)
