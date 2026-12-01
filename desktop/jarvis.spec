# PyInstaller recipe for the Jarvis desktop app (one folder: fast start, fewer antivirus false alarms than one-file).
# Build with desktop\build.ps1, which runs:  pyinstaller desktop\jarvis.spec --noconfirm
from pathlib import Path

ROOT = Path(SPECPATH).parent

a = Analysis(
    [str(ROOT / "desktop" / "jarvis_desktop.py")],
    pathex=[str(ROOT)],
    datas=[
        (str(ROOT / "static"), "static"),
        (str(ROOT / "jarvis_config.json"), "."),
    ],
    hiddenimports=[
        "app",
        # uvicorn picks these at runtime by name
        "uvicorn.logging", "uvicorn.loops.auto", "uvicorn.loops.asyncio", "uvicorn.protocols.http.auto",
        "uvicorn.protocols.http.h11_impl", "uvicorn.protocols.websockets.auto", "uvicorn.lifespan.on",
        "msal_extensions",
    ],
    excludes=["tkinter", "pytest", "gateway", "anthropic", "PyInstaller"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="Jarvis",
    icon=str(ROOT / "desktop" / "jarvis.ico"),
    console=False,                 # no black console window
    version=str(ROOT / "desktop" / "version_info.txt"),
)
coll = COLLECT(exe, a.binaries, a.datas, name="Jarvis")
