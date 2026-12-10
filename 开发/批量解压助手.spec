# -*- mode: python ; coding: utf-8 -*-
"""批量解压助手 —— PyInstaller 打包配置。

本文件位于 开发\ 子目录，但所有输入都在项目根目录。用 SPECPATH（PyInstaller
注入的 spec 所在目录）推导根目录，这样无论从哪个工作目录调用都能正确打包：

    pyinstaller 开发\批量解压助手.spec        # 项目根目录下执行
    cd 开发 && pyinstaller 批量解压助手.spec   # 或在 开发\ 里执行，均可

产物固定输出到 <项目根>\批量解压助手.exe —— 也就是用户双击的那个位置。
"""
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent      # noqa: F821 (PyInstaller 注入)
DEV = Path(SPECPATH).resolve()              # 本 spec 所在目录（开发\）


def r(*parts):
    """项目根目录下的路径（转成字符串，PyInstaller 只接受 str）。"""
    return str(ROOT.joinpath(*parts))


def d(*parts):
    """开发目录下的路径。"""
    return str(DEV.joinpath(*parts))


a = Analysis(
    [r('launcher.py')],
    pathex=[str(ROOT)],
    binaries=[(r('bin', '7z-26.06', '7z.exe'), '.'), (r('bin', '7z-26.06', '7z.dll'), '.')],
    datas=[(r('解压助手.pyw'), '.'), (r('bin', '7z-26.06', 'License.txt'), '.')],
    hiddenimports=['tkinter.filedialog', 'tkinter.messagebox', 'tkinter.scrolledtext',
                   'tkinter.ttk', 'tkinter.font', 'tkinter.constants'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='批量解压助手',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[d('app.ico')],
)
