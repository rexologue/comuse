# The desktop program (desktop/): one folder with the agent, its Python, the built web
# page and uv; on macOS wrapped into comuse.app.
#
#   cd web && npm run build && cd ..
#   uv run --extra desktop pyinstaller comuse.spec --noconfirm
#
# → dist/comuse.app (macOS) or dist/comuse/comuse.exe (Windows). Build on the system
# the program is for: PyInstaller does not cross-compile.

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata


ROOT = Path(SPECPATH)
WEB = ROOT / "web" / "dist"

if not (WEB / "index.html").is_file():
    raise SystemExit("Нет собранного веба: cd web && npm run build")

# Our packages: the built-in commands are found by walking internal_tools, the services
# are imported by name: nothing of them may be left out.
PACKAGES = ["agent_loop", "common", "compiler", "desktop", "executor", "internal_tools", "main", "runner", "scheduler"]
# Listed from the files: collect_submodules imports in a child process that does not
# see this folder.
hidden = [
    ".".join(path.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__")
    for package in PACKAGES
    for path in (ROOT / package).rglob("*.py")
    if "migrations" not in path.parts
]
hidden += ["single_app", "launcher"]
# Loaded by name at run time (uvicorn's loops and protocols, keyring's backends).
hidden += collect_submodules("uvicorn") + collect_submodules("keyring.backends")

datas = [
    (str(WEB), "web"),
    # Alembic reads the migrations as files; the plugin shim runs under the plugin's Python.
    (str(ROOT / "common" / "storage" / "migrations"), "common/storage/migrations"),
    (str(ROOT / "executor" / "plugins" / "shim.py"), "executor/plugins"),
]
datas += collect_data_files("docxtpl") + collect_data_files("docx") + collect_data_files("pdfminer")
# Packages that look up their own version or entry points.
for name in ("keyring", "mcp", "fastapi", "uvicorn", "pydantic", "sse-starlette", "charset-normalizer"):
    datas += copy_metadata(name)

# uv makes plugins' environments (executor/plugins/deps.py looks for it in bin/).
uv = Path(sys.prefix) / ("Scripts/uv.exe" if os.name == "nt" else "bin/uv")
binaries = [(str(uv), "bin")]

icon = ROOT / "desktop" / ("comuse.icns" if sys.platform == "darwin" else "comuse.ico")

a = Analysis(
    [str(ROOT / "comuse_app.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden,
    excludes=["tkinter", "pytest", "IPython"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="comuse",
    console=False,
    icon=str(icon) if icon.is_file() else None,
)
coll = COLLECT(exe, a.binaries, a.datas, name="comuse")

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="comuse.app",
        icon=str(icon) if icon.is_file() else None,
        bundle_identifier="com.comuse.desktop",
        version="1.0.0",
        info_plist={
            "CFBundleDisplayName": "comuse",
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "12.0",
            # The working folder is ~/Documents/comuse by default.
            "NSDocumentsFolderUsageDescription": "comuse работает с документами в рабочей папке.",
        },
    )
