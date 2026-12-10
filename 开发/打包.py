# -*- coding: utf-8 -*-
"""批量解压助手 —— 打包脚本（在项目根目录或 开发\\ 下运行都可以）。

为什么用 Python 而不是纯批处理：中文文件名（解压助手.pyw、批量解压助手.exe）
在 cmd 批处理里受控制台代码页影响，UTF-8 / GBK 任选一种都会在另一种环境下乱码，
导致「找不到文件」或把路径拆断。Python 在 Windows 上全程走 Unicode API，没有这个问题。

用法：
    python 开发\\打包.py            # 或双击 开发\\build.bat（它只是调用本脚本）

产物：<项目根>\\批量解压助手.exe + 批量解压助手.exe.sha256
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

DEV = Path(__file__).resolve().parent          # 开发\
ROOT = DEV.parent                              # 项目根
SPEC = DEV / "批量解压助手.spec"
ICON = DEV / "app.ico"
EXE = ROOT / "批量解压助手.exe"

# 打包必需的输入（缺任何一个都在动手前就报错，不留半成品）
REQUIRED = [
    ROOT / "engine.py",
    ROOT / "ui_theme.py",
    ROOT / "launcher.py",
    ROOT / "解压助手.pyw",
    ROOT / "bin" / "7z-26.06" / "7z.exe",
    ROOT / "bin" / "7z-26.06" / "7z.dll",
    ROOT / "bin" / "7z-26.06" / "License.txt",
    ICON,
    SPEC,
]


def say(msg: str = "") -> None:
    print(msg, flush=True)


def check_pyinstaller() -> bool:
    try:
        import PyInstaller  # noqa: F401
        return True
    except ImportError:
        return False


def main() -> int:
    say(f"项目根目录：{ROOT}")
    say()

    say("[1/3] 检查 PyInstaller ...")
    if not check_pyinstaller():
        say("    未安装，正在安装 ...")
        r = subprocess.run([sys.executable, "-m", "pip", "install", "pyinstaller"])
        if r.returncode != 0:
            say("[失败] PyInstaller 安装失败。请手动执行：pip install pyinstaller")
            return 1

    say("[2/3] 检查打包源文件 ...")
    missing = [p for p in REQUIRED if not p.exists()]
    if missing:
        for p in missing:
            say(f"[失败] 缺少文件：{p}")
        return 1

    say("[3/3] 开始打包（约 30 秒）...")
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--distpath", str(ROOT),
        "--workpath", str(DEV / "build"),
        str(SPEC),
    ]
    r = subprocess.run(cmd)
    if r.returncode != 0:
        say("[失败] 打包失败，请查看上方错误信息")
        return 1

    say()
    say("生成 SHA-256 校验值 ...")
    r = subprocess.run([sys.executable, str(DEV / "生成校验值.py"), str(EXE)])
    if r.returncode != 0:
        say("[警告] 校验值生成失败，exe 本身已打包完成")

    say()
    say("=" * 60)
    say(" 打包完成")
    say(f"  产物：{EXE}")
    say(f"  校验：{EXE}.sha256")
    say("  发出去只需要 exe 这一个文件。")
    say("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
