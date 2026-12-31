# PyInstaller recipe for FWres.exe: one file, no console window.
#
#     python -m PyInstaller fwres.spec          ->  dist/FWres.exe
#
# No firmware image is packed in; open one with File > Open firmware...
from PyInstaller.utils.hooks import collect_submodules

a = Analysis(
    ["fwres_launcher.py"],
    pathex=["."],
    # fwres imports its tabs and decoders by name, so they are listed here
    hiddenimports=collect_submodules("fwres") + collect_submodules("s2build"),
    datas=[("fwres/fwres.ico", "fwres")],
    # serial: fwres's own Win32 port code is the one that is tested
    excludes=["serial", "capstone", "matplotlib", "scipy", "pandas", "pytest",
              "IPython"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas,
    name="FWres",
    console=False,
    upx=False,
    icon="fwres/fwres.ico",
)
