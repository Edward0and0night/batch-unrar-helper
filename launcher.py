# -*- coding: utf-8 -*-
"""批量解压助手 —— 打包入口（v5.0）。

exe 双击后从这里进入。与「解压助手.pyw」直接运行的区别只有两点：
  1) 启动期任何异常都被接住，写进运行目录的 crash.log 并弹中文对话框；
  2) windowed 模式下 sys.stdout/stderr 的兜底，避免 print() 撞 AttributeError。

源码运行时仍然双击「解压助手.pyw」——它不经过这里，行为与 v4.x 完全一致。
"""
from __future__ import annotations

import importlib.util
import os
import sys
import traceback
from pathlib import Path

# 显式导入：界面文件是运行时按路径加载的，PyInstaller 的静态分析看不到它对
# engine / ui_theme 的依赖。这里导一次，确保两个模块被打进 exe（也顺带在启动
# 早期就暴露缺失，而不是点了按钮才炸）。
# v5.1（P3-4）：导入本身也可能失败（资源缺失/被策略拦截），因此移到 main() 的
# try 内——导入失败的证据也必须写进 crash.log，而不是静默弹一个无日志的框。
# PyInstaller 在模块级解析 import 语句，放函数体一样会被静态分析捕获。

APP_NAME = "批量解压助手"


def _data_dir() -> Path:
    """与 engine._data_dir() 同一规则：frozen 时落 %LOCALAPPDATA%，否则文件旁。"""
    if getattr(sys, "frozen", False):
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        return (Path(base) if base else Path.home()) / APP_NAME
    return Path(__file__).resolve().parent


def _write_crash_log(exc: BaseException) -> str:
    """尽力而为地留下证据；自身再失败也不能再抛。"""
    try:
        d = _data_dir()
        d.mkdir(parents=True, exist_ok=True)
        path = d / "crash.log"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n===== 启动失败 =====\n")
            fh.write(f"frozen={getattr(sys, 'frozen', False)}  "
                     f"exe={sys.executable}\n")
            fh.write(f"python={sys.version}\n")
            fh.write(traceback.format_exc())
        return str(path)
    except Exception:
        return ""


def _show_error(msg: str) -> None:
    """不依赖 Tk 的兜底提示（Tk 本身坏了也要能弹出来）。"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            None, msg, APP_NAME, 0x10)  # MB_ICONERROR
    except Exception:
        pass


def _load_gui():
    """加载「解压助手.pyw」（打包后它作为数据文件在内嵌目录里）。"""
    candidates = []
    here = Path(__file__).resolve().parent
    candidates.append(here / "解压助手.pyw")
    mei = getattr(sys, "_MEIPASS", None)
    if mei:
        candidates.append(Path(mei) / "解压助手.pyw")
    for p in candidates:
        if p.is_file():
            spec = importlib.util.spec_from_file_location("unpack_gui", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise FileNotFoundError("找不到界面文件 解压助手.pyw（打包资源缺失）")


def _enable_dpi_awareness() -> None:
    """P3-3：在创建 Tk 根窗口之前设置进程 DPI 感知，否则窗口会被系统拉伸发虚。"""
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def main() -> int:
    if sys.stdout is None or sys.stderr is None:
        _null = open(os.devnull, "w", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = _null
        if sys.stderr is None:
            sys.stderr = _null

    try:
        # 模块级导入（PyInstaller 依赖静态分析看到它们）——失败也走 crash.log。
        import engine  # noqa: F401
        import ui_theme  # noqa: F401
        _enable_dpi_awareness()
        gui = _load_gui()
        app = gui.App()
        app.mainloop()
        return 0
    except BaseException as exc:  # 含 SystemExit：双击场景下都该留证据
        log = _write_crash_log(exc)
        _show_error(
            "程序启动失败，无法打开窗口。\n\n"
            f"{type(exc).__name__}: {exc}\n\n"
            + (f"详细日志已写入：\n{log}\n" if log else "（日志写入也失败了）")
            + "\n请把上面这个文件发给开发者，或尝试重新下载。"
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())