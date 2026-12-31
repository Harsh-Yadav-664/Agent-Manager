# PyInstaller: one folder with two programs that share their files.
#   AgentManager.exe  the app (never shows a console)
#   agm.exe           the command line, also used by agents (MCP) and the scheduler
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

root = Path(SPECPATH).parent
icon = str(root / "src" / "agent_manager" / "web" / "icon.ico")
a = Analysis(
    [str(Path(SPECPATH) / "entry.py")],
    pathex=[str(root / "src")],
    datas=collect_data_files("agent_manager", includes=["web/*"])
    + collect_data_files("tzdata")
    + copy_metadata("mcp"),
    hiddenimports=collect_submodules("agent_manager")
    + collect_submodules("mcp.server")
    + ["pystray._win32"],
    excludes=["tkinter", "pytest", "numpy", "IPython"],
)
pyz = PYZ(a.pure)
common = dict(exclude_binaries=True, icon=icon, upx=False)
gui = EXE(pyz, a.scripts, name="AgentManager", console=False, **common)
cli = EXE(pyz, a.scripts, name="agm", console=True, **common)
COLLECT(gui, cli, a.binaries, a.datas, name="AgentManager", upx=False)
