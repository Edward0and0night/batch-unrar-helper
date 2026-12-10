# -*- coding: utf-8 -*-
"""批量解压助手 —— 图形界面（双击本文件即可打开窗口）。"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import queue
import shutil as shutil
import sys
import threading
import time
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

import tkinter as tk

import engine
import ui_theme

# ---------------------------------------------------------------- 无控制台兜底（v5.0）
# exe 以 --windowed 打包后 sys.stdout / sys.stderr 为 None，任何一句 print() 都会抛
# AttributeError。GUI 主流程走 GuiReporter 碰不到，但 engine.Reporter 的默认实现、
# 以及第三方库的写屏都可能踩到。这里在导入期就把它们指向空设备，行为与有控制台一致。
if sys.stdout is None or sys.stderr is None:
    _null = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = _null
    if sys.stderr is None:
        sys.stderr = _null

CONFIG_FILE = engine.APP_DIR / "config.json"
DEFAULTS = {
    "password": "",
    "folder_roots": "",
    "folder_out": "",
    "remember_password": True,
    "delete_original": False,
    "clean_empty_boxes": False,
    "extra_formats": False,
    "conflict_rename": False,
    "sevenzip_path": "",
    "dark_theme": False,
    "zoom_offset": 0.0,
}


LEGACY_KEYS = ("folder_small", "folder_split")
GUI_LOG_KEEP_LINES = 3000  # 界面日志只留最近这些行；完整日志始终在 logs\ 落盘
# 用户确认关闭后最多等 worker 自行收尾这么久（秒）。7z 被杀毒软件挂起时停止路径
# 可能无限期卡住，窗口跟着挂死，用户只能强杀进程——那反而可能打断 save_state。
CLOSE_FORCE_AFTER_S = 60
_CONFEG_WARNINGS: list[str] = []  # load_config 收集的字段级告警，由 _apply_config 输出


# ---------------------------------------------------------------- 密码落盘加密（DPAPI）

class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32),
                ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_crypt(func_name: str, data: bytes) -> bytes:
    """当前用户 scope 的 DPAPI 加/解密；换 Windows 账号/机器解不开。"""
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    blob_in = _DataBlob(len(data), ctypes.cast(ctypes.create_string_buffer(data),
                                              ctypes.POINTER(ctypes.c_char)))
    blob_out = _DataBlob()
    fn = getattr(crypt32, func_name)
    fn.argtypes = [ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                   ctypes.POINTER(_DataBlob)]
    fn.restype = ctypes.c_bool
    ok = fn(ctypes.byref(blob_in), None, None, None, None, 0,
            ctypes.byref(blob_out))
    if not ok:
        raise OSError(f"{func_name} 失败（Windows 错误 {ctypes.GetLastError()}）")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def encrypt_password(plain: str) -> str:
    if not plain:
        return ""
    return base64.b64encode(_dpapi_crypt("CryptProtectData",
                                         plain.encode("utf-8"))).decode("ascii")


def decrypt_password(enc: str) -> str:
    if not enc:
        return ""
    return _dpapi_crypt("CryptUnprotectData",
                        base64.b64decode(enc)).decode("utf-8")


def _coerce_cfg(cfg: dict, data: dict) -> None:
    """P2-4：逐个字段按 DEFAULTS 的类型校验，非法字段回退默认值。

    否则一个坏字段就能让启动崩溃：zoom_offset 字符串 → float() ValueError、
    folder_roots 数组 → split_paths() 崩、folder_out 非字符串 → Path() 崩、
    布尔字段写成字符串 "true" → 错误真值。启动绝不能因单个坏字段直接崩。
    """
    for key, default in DEFAULTS.items():
        if key not in data:
            continue
        val = data[key]
        if isinstance(default, bool):
            # 显式要求真正的 bool：字符串 "true"/"1" 不当真值，避免误开删除。
            if isinstance(val, bool):
                cfg[key] = val
            else:
                _CONFEG_WARNINGS.append(f"配置项 {key} 类型非法（应为布尔），已回退默认。")
        elif isinstance(default, float):
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                cfg[key] = float(val)
            else:
                _CONFEG_WARNINGS.append(f"配置项 {key} 类型非法（应为数字），已回退默认。")
        else:  # str
            if isinstance(val, str):
                cfg[key] = val
            else:
                _CONFEG_WARNINGS.append(f"配置项 {key} 类型非法（应为文本），已回退默认。")
    # zoom_offset 夹到手动微调范围内，防呆。
    try:
        cfg["zoom_offset"] = max(-0.3, min(0.6, float(cfg.get("zoom_offset", 0.0))))
    except (TypeError, ValueError):
        cfg["zoom_offset"] = 0.0
    # 密码密文同样是文本。
    if "password_enc" in data and isinstance(data["password_enc"], str):
        cfg["password_enc"] = data["password_enc"]


def load_config() -> dict:
    _CONFEG_WARNINGS.clear()
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_FILE, encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return cfg
    except (OSError, ValueError):
        # 配置损坏：先留一份现场供人工排查，再当空表（绝不能静默覆盖唯一旧文件）。
        # 与 state.json 同一套轮换，连续损坏时前几份现场不会被顶掉。
        try:
            engine.keep_backup(CONFIG_FILE)
        except OSError:
            pass
        _CONFEG_WARNINGS.append(
            "配置文件损坏，已备份为 config.json.bak（保留最近 3 份）并回退默认值。")
        return cfg
    if not isinstance(data, dict):
        _CONFEG_WARNINGS.append("配置文件不是对象，已回退默认值。")
        return cfg
    _coerce_cfg(cfg, data)
    # 旧版把两个文件夹分开存的兼容字段（合法字符串才收）。
    for key in LEGACY_KEYS:
        if isinstance(data.get(key), str):
            cfg[key] = data[key]
    return cfg


def save_config(cfg: dict) -> None:
    # 运行目录可能在运行期间消失（exe 版数据目录落在 %TEMP% 下，会被清理工具删掉；
    # 源码版可能把文件夹整体移走）。先重建父目录，否则 config.tmp 写入直接失败，
    # 用户关窗时就会看到「配置保存失败：No such file or directory」的弹窗。
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, CONFIG_FILE)


class GuiReporter(engine.Reporter):
    def __init__(self, q: queue.Queue):
        self.q = q

    def line(self, text: str, tag: str = "info") -> None:
        self.q.put(("line", (tag, text)))

    def item_start(self, name: str, display: str | None = None) -> None:
        # P2-1：把身份（job_id）与显示文本一起送进队列，收端按身份比对进度。
        self.q.put(("start", (name, display if display is not None else name)))

    def item_end(self, name: str, status: str, detail: str,
                 meta: dict | None = None) -> None:
        self.q.put(("end", (name, status, detail, meta or {})))

    def jobs_found(self, total: int) -> None:
        self.q.put(("total", total))

    def progress(self, name: str, percent: int) -> None:
        self.q.put(("pct", (name, percent)))

    def done(self, summary: str, result: dict | None = None) -> None:
        self.q.put(("done", (summary, result or {})))


def _enable_dpi_awareness() -> None:
    """P3-3：在创建 Tk 根窗口之前设置进程 DPI 感知，否则窗口会被系统拉伸发虚。

    幂等且不抛：老系统/已设置过则静默跳过。
    """
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("批量解压助手")
        self.geometry("1000x840")
        self.minsize(880, 660)
        self.q: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.done_count = 0
        self.total_count = 0
        self.current_name = ""
        self.current_job_id = ""
        self.cfg = load_config()
        self.close_pending = False
        self._stop_requested_at = None  # 本轮第一次请求停止的时刻（time.monotonic）
        self.run_controls = []
        self.btn_empty_start = None   # 空状态里的「开始解压」按钮（P3-1）
        self.results: list[dict] = []   # 本轮逐任务结果（结果标签页的数据源）
        self._row_iid = 0
        self._zoom_offset = 0.0         # 手动微调量，叠加在「按窗口尺寸自动算」的基准上
        self._resize_job = None
        self._poll_job = None
        self._zooming = False
        self._closing = False
        self._build()
        self._apply_config()
        self._env_report()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Configure>", self._on_configure)
        self._poll_job = self.after(120, self._poll)

    # ---------- 界面 ----------
    def _build(self):
        # 高分屏下按系统 DPI 渲染，不再发虚；老系统/已设置过则静默跳过。
        # P3-3：正常入口在 app.__main__ / launcher 里、建根窗口前就设好了，
        # 这里只作幂等兜底（直接调用 App() 的场景）。
        _enable_dpi_awareness()

        # 缩放改由窗口尺寸自动决定，配置里只保存用户的「手动偏移量」
        try:
            self._zoom_offset = float(self.cfg.get("zoom_offset", 0.0) or 0.0)
        except (TypeError, ValueError):
            self._zoom_offset = 0.0  # 已被 load_config 校验过，双保险
        ui_theme.set_scale(1.0)
        ui_theme.apply_theme(self, dark=bool(self.cfg.get("dark_theme", False)))
        self._icon_images = {}  # 保持 PhotoImage 引用，防止被 GC 掉

        def pad(n: int) -> int:
            """内边距随字号缩放，保证放大后留白比例不变。"""
            return ui_theme._pad(n)

        # 状态栏先占住底部，再让内容区填满剩余空间（pack 顺序决定优先级）。
        self.status_bar = tk.Frame(self, height=26)
        self.status_bar.pack(fill="x", side="bottom")
        self.status_bar.pack_propagate(False)
        self.lbl_status_dot = tk.Label(self.status_bar, text="●",
                                       font=("Microsoft YaHei UI", 8))
        self.lbl_status_dot.pack(side="left", padx=(14, 6))
        self.var_status = tk.StringVar(value="就绪")
        self.lbl_status = tk.Label(self.status_bar, textvariable=self.var_status,
                                   font=ui_theme.FONT_SMALL, anchor="w")
        self.lbl_status.pack(side="left")
        self.var_status_right = tk.StringVar(value="")
        self.lbl_status_right = tk.Label(self.status_bar,
                                         textvariable=self.var_status_right,
                                         font=ui_theme.FONT_SMALL, anchor="e")
        self.lbl_status_right.pack(side="right", padx=(0, 14))

        outer = tk.Frame(self, background=ui_theme.colors()["bg"])
        outer.pack(fill="both", expand=True, padx=14, pady=(12, 6))
        self.outer = outer

        # ---------- 顶部标题栏（唯一的品牌行，不再与卡片标题重复） ----------
        topbar = tk.Frame(outer, background=ui_theme.colors()["bg"])
        topbar.pack(fill="x", pady=(0, 10))
        self.lbl_brand = tk.Label(topbar, text="批量解压助手",
                                  font=("Microsoft YaHei UI", 12, "bold"),
                                  anchor="w")
        self.lbl_brand.pack(side="left")
        self.lbl_mode = tk.Label(topbar, text="", font=ui_theme.FONT_SMALL,
                                 anchor="w")
        self.lbl_mode.pack(side="left", padx=(10, 0))
        self.btn_theme = ttk.Button(topbar, text="深色", style="Topbar.TButton",
                                    width=6, command=self._toggle_theme)
        self.btn_theme.pack(side="right")

        # ---------- 卡片 1：解压设置 ----------
        card1, body1 = ui_theme.make_card(
            outer, "解压设置", "扫描所选文件夹及其下一层子文件夹", icon="▤")
        card1.pack(fill="x", pady=(0, pad(8)))
        card1.configure(background=ui_theme.colors()["surface"])
        self.card_widgets = [card1]

        body1.columnconfigure(1, weight=1)

        def row(r, label):
            lab = tk.Label(body1, text=label, anchor="e", width=12,
                           background=ui_theme.colors()["surface"],
                           foreground=ui_theme.colors()["fg"], font=ui_theme.FONT_UI)
            lab.grid(row=r, column=0, sticky="e", padx=(0, pad(10)), pady=(0, pad(8)))
            return lab

        def entry(r, var, show=""):
            # sticky="nsew"：同一 grid 行里撑满行高，自动与按钮等高
            # （行高由该行最高的控件决定，这里通常是按钮）。
            widget = ttk.Entry(body1, textvariable=var, show=show)
            widget.grid(row=r, column=1, sticky="nsew", pady=(0, pad(8)))
            return widget

        def sub_row(r, *widgets):
            """按钮行：与输入框同一行、同一高度（固定高容器 + fill）。"""
            frame = tk.Frame(body1, background=ui_theme.colors()["surface"])
            frame.grid(row=r, column=2, sticky="nsw", padx=(pad(8), 0),
                       pady=(0, pad(8)))
            frame.rowconfigure(0, weight=1)
            for w in widgets:
                w(frame)
            return frame

        def card_label(parent, text):
            return tk.Label(parent, text=text,
                            background=ui_theme.colors()["surface"],
                            foreground=ui_theme.colors()["faint"],
                            font=ui_theme.FONT_SMALL)

        # 统一密码
        row(0, "统一密码")
        self.var_pwd = tk.StringVar()
        self.ent_pwd = entry(0, self.var_pwd, show="•")
        self.var_show = tk.BooleanVar(value=False)
        self.var_remember = tk.BooleanVar(value=True)

        def _pwd_sub(f):
            ttk.Button(f, text="清空", style="Ghost.TButton",
                       command=self._clear_password).pack(side="left", fill="both")
            ttk.Checkbutton(f, text="显示密码", variable=self.var_show,
                            command=self._toggle_show).pack(side="left", padx=(10, 0))
            ttk.Checkbutton(f, text="记住密码（已加密）", variable=self.var_remember,
                            command=self._remember_changed).pack(side="left", padx=(10, 0))

        sub_row(0, _pwd_sub)

        # 压缩包文件夹
        row(2, "压缩包文件夹")
        self.var_roots = tk.StringVar()
        self.ent_roots = entry(2, self.var_roots)

        def _roots_sub(f):
            ttk.Button(f, text="添加", command=self._add_root).pack(side="left", fill="both")
            ttk.Button(f, text="重选", command=self._replace_root).pack(
                side="left", padx=(pad(6), 0), fill="both")
            ttk.Button(f, text="清空", style="Ghost.TButton",
                       command=self._clear_roots).pack(side="left", padx=(pad(6), 0), fill="both")


        sub_row(2, _roots_sub)

        # 解压结果放到
        row(4, "解压结果放到")
        self.var_out = tk.StringVar()
        self.ent_out = entry(4, self.var_out)

        def _out_sub(f):
            ttk.Button(f, text="浏览",
                       command=lambda: self._browse(self.var_out)).pack(side="left", fill="both")
            ttk.Button(f, text="清空", style="Ghost.TButton",
                       command=lambda: self.var_out.set("")).pack(
                side="left", padx=(pad(6), 0), fill="both")


        sub_row(4, _out_sub)

        # ---------- 卡片 2：安全选项 ----------
        card2, body2 = ui_theme.make_card(
            outer, "安全选项", "删除不可恢复，默认演练", icon="⛨")
        card2.pack(fill="x", pady=(0, pad(8)))
        self.card_widgets.append(card2)

        self.var_delete = tk.BooleanVar(value=False)
        self.var_boxes = tk.BooleanVar(value=False)

        sw1 = tk.Frame(body2, background=ui_theme.colors()["surface"])
        sw1.pack(fill="x", pady=(0, pad(8)))
        sw1.columnconfigure(1, weight=1)
        self.chk_delete = ttk.Checkbutton(
            sw1, text="解压成功后自动删除原压缩包",
            variable=self.var_delete, command=self._mode_changed,
            style=ui_theme.switch_style())
        self.chk_delete.grid(row=0, column=0, sticky="w")
        self.lbl_pill = tk.Label(sw1, text="演练模式", font=ui_theme.FONT_SMALL,
                                 padx=8, pady=2)
        self.lbl_pill.grid(row=0, column=2, sticky="e")

        sw2 = tk.Frame(body2, background=ui_theme.colors()["surface"])
        sw2.pack(fill="x")
        sw2.columnconfigure(1, weight=1)
        self.chk_boxes = ttk.Checkbutton(
            sw2, text="原包删除后，清掉已空了的下载子文件夹",
            variable=self.var_boxes, style=ui_theme.switch_style())
        self.chk_boxes.grid(row=0, column=0, sticky="w")

        # ---------- 卡片 3：高级选项（可折叠） ----------
        card3 = tk.Frame(outer, background=ui_theme.colors()["surface"],
                         highlightbackground=ui_theme.colors()["border"],
                         highlightcolor=ui_theme.colors()["border"],
                         highlightthickness=1, borderwidth=0)
        card3.pack(fill="x", pady=(0, pad(8)))
        self.card_widgets.append(card3)
        inner3 = tk.Frame(card3, background=ui_theme.colors()["surface"])
        inner3.pack(fill="both", expand=True, padx=14, pady=10)

        head3 = tk.Frame(inner3, background=ui_theme.colors()["surface"])
        head3.pack(fill="x")
        # 折叠开关用「三角箭头 + 文字」的普通按钮：tk.Checkbutton 的
        # 原生方块指示器在自绘主题下很突兀，也容易被误读成复选框。
        self.var_adv_open = tk.BooleanVar(value=False)
        self.btn_adv = tk.Label(
            head3, text="▸  高级选项", anchor="w", cursor="hand2",
            background=ui_theme.colors()["surface"],
            foreground=ui_theme.colors()["fg"], font=ui_theme.FONT_TITLE,
            padx=0, pady=0)
        self.btn_adv.pack(side="left")
        self.btn_adv.bind("<Button-1>", lambda e: self._toggle_advanced())
        tk.Label(head3, text="扩展格式 · 冲突改名 · 7z 路径",
                 background=ui_theme.colors()["surface"],
                 foreground=ui_theme.colors()["faint"],
                 font=ui_theme.FONT_SMALL).pack(side="right")

        self.adv_body = tk.Frame(inner3, background=ui_theme.colors()["surface"])
        # 初始收起：不 pack
        adv = self.adv_body
        self.var_extra = tk.BooleanVar(value=False)
        self.var_rename = tk.BooleanVar(value=False)

        r1 = tk.Frame(adv, background=ui_theme.colors()["surface"])
        r1.pack(fill="x", pady=(10, 10))
        r1.columnconfigure(1, weight=1)
        self.chk_extra = ttk.Checkbutton(
            r1, text="同时处理 zip / 7z / 001 分卷",
            variable=self.var_extra, style=ui_theme.switch_style())
        self.chk_extra.grid(row=0, column=0, sticky="w")
        card_label(r1, "与 RAR 走同一套校验和删除闸门，默认关闭").grid(
            row=1, column=0, sticky="w", padx=(28, 0), pady=(2, 0))

        r2 = tk.Frame(adv, background=ui_theme.colors()["surface"])
        r2.pack(fill="x", pady=(0, 12))
        r2.columnconfigure(1, weight=1)
        self.chk_rename = ttk.Checkbutton(
            r2, text="同名冲突时自动改名（名__2）",
            variable=self.var_rename, style=ui_theme.switch_style())
        self.chk_rename.grid(row=0, column=0, sticky="w")
        card_label(r2, "历史结果仍完整时照常跳过，绝不覆盖").grid(
            row=1, column=0, sticky="w", padx=(28, 0), pady=(2, 0))

        r3 = tk.Frame(adv, background=ui_theme.colors()["surface"])
        r3.pack(fill="x")
        r3.columnconfigure(1, weight=1)
        tk.Label(r3, text="7z 路径", width=12, anchor="e",
                 background=ui_theme.colors()["surface"],
                 foreground=ui_theme.colors()["fg"],
                 font=ui_theme.FONT_UI).grid(row=0, column=0, sticky="e",
                                             padx=(0, pad(10)))
        self.var_7z = tk.StringVar()
        # sticky="nsew" 与主卡片一致：自动撑满行高、与按钮严格对齐
        ttk.Entry(r3, textvariable=self.var_7z).grid(
            row=0, column=1, sticky="nsew")
        ttk.Button(r3, text="浏览…", command=self._browse_7z).grid(
            row=0, column=2, sticky="ns", padx=(pad(6), 0))
        card_label(adv, "留空 = 自动探测（安装路径 / 注册表 / PATH）").pack(
            anchor="w", padx=(94, 0), pady=(4, 0))

        # ---------- 操作条 ----------
        # 用 grid + sticky="ns" 而不是 pack：主按钮是粗体，字形行高比常规体
        # 多 1px，pack 下会各自按自身高度排，看起来高矮不一。grid 里同一行
        # 的控件被 sticky="ns" 拉到同一行高，三个按钮严格等高。
        btns = ttk.Frame(outer)
        btns.pack(fill="x", pady=(4, 10))
        btns.rowconfigure(0, weight=1)
        self.btn_start = ttk.Button(btns, text="▶  开始解压", style="Primary.TButton",
                                    command=self._start, width=14)
        self.btn_start.grid(row=0, column=0, sticky="ns")
        self.btn_stop = ttk.Button(btns, text="■  停止", style="Danger.TButton",
                                   state="disabled", width=9, command=self._stop)
        self.btn_stop.grid(row=0, column=1, sticky="ns", padx=(8, 0))
        self.btn_rebind = ttk.Button(btns, text="结果搬家…", width=11,
                                     command=self._rebind)
        self.btn_rebind.grid(row=0, column=2, sticky="ns", padx=(8, 0))

        prog_wrap = ttk.Frame(btns)
        prog_wrap.grid(row=0, column=3, sticky="nsew", padx=(16, 0))
        btns.columnconfigure(3, weight=1)
        self.var_progress = tk.StringVar(value="就绪")
        self.lbl_progress = tk.Label(prog_wrap, textvariable=self.var_progress,
                                     font=ui_theme.FONT_SMALL, anchor="e")
        self.lbl_progress.pack(side="right", padx=(10, 0))
        self.progress_bar = ttk.Progressbar(prog_wrap, mode="determinate",
                                            maximum=100)
        self.progress_bar.pack(side="right", fill="x", expand=True)

        # ---------- 标签页：日志 / 结果 ----------
        # 最后 pack 且 expand=True：窗口变高时优先给它空间，卡片保持自然高度。
        self.notebook = ttk.Notebook(outer)
        self.notebook.pack(fill="both", expand=True)

        log_tab = tk.Frame(self.notebook, background=ui_theme.colors()["surface"])
        self.notebook.add(log_tab, text="运行日志")
        self.txt = scrolledtext.ScrolledText(
            log_tab, height=6, state="disabled", wrap="word",
            font=ui_theme.FONT_MONO, borderwidth=0, relief="flat",
            padx=10, pady=8)
        self.txt.pack(fill="both", expand=True)
        for tag, key in (("info", "fg"), ("ok", "success"),
                         ("warn", "warn"), ("err", "danger"),
                         ("dim", "faint")):
            self.txt.tag_configure(tag, foreground=ui_theme.colors()[key])

        result_tab = tk.Frame(self.notebook, background=ui_theme.colors()["surface"])
        self.notebook.add(result_tab, text="本轮结果")

        tools = tk.Frame(result_tab, background=ui_theme.colors()["surface"])
        tools.pack(fill="x", padx=8, pady=(8, 8))
        ttk.Label(tools, text="筛选").pack(side="left")
        self.var_filter = tk.StringVar(value="全部")
        self.cmb_filter = ttk.Combobox(tools, textvariable=self.var_filter,
                                       width=10, state="readonly",
                                       values=("全部", "需处理", "成功", "跳过"))
        self.cmb_filter.pack(side="left", padx=(6, 0))
        self.cmb_filter.bind("<<ComboboxSelected>>",
                             lambda event: self._refresh_tree())
        self.btn_retry = ttk.Button(tools, text="重试失败项", width=11,
                                    state="disabled", command=self._retry_failed)
        self.btn_retry.pack(side="right")
        self.btn_open = ttk.Button(tools, text="打开位置", width=9,
                                   state="disabled",
                                   command=self._open_result_location)
        self.btn_open.pack(side="right", padx=(0, 6))

        tree_wrap = tk.Frame(result_tab, background=ui_theme.colors()["surface"])
        tree_wrap.pack(fill="both", expand=True)
        self.tree_wrap = tree_wrap
        self.tree = ttk.Treeview(tree_wrap, columns=("name", "status", "detail"),
                                 show="headings", selectmode="browse", height=8)
        for col, text, width, stretch, anchor in (
                ("name", "名称", 240, False, "w"),
                ("status", "状态", 96, False, "w"),
                ("detail", "原因与耗时", 420, True, "w")):
            self.tree.heading(col, text=text, anchor=anchor)
            self.tree.column(col, width=width, stretch=stretch, anchor=anchor)
        vsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="left", fill="y")
        for tag, key in (("ok", "success"), ("bad", "danger"),
                         ("benign", "faint")):
            self.tree.tag_configure(tag, foreground=ui_theme.colors()[key])
        self.tree.bind("<Double-1>", lambda event: self._open_result_location())

        # 空状态占位（与结果表互斥显示）。必须挂在 result_tab 上：
        # tree_wrap 被 pack_forget 时，它的子控件会跟着一起消失。
        self.empty_frame = tk.Frame(result_tab, background=ui_theme.colors()["surface"])

        # ---------- 状态栏已在上方创建 ----------
        # 按钮放在子 Frame 里，必须递归收集，否则运行中漏禁用。
        self.run_controls = []

        def _collect(widget):
            for child in widget.winfo_children():
                if isinstance(child, (ttk.Entry, ttk.Button, ttk.Checkbutton)):
                    self.run_controls.append(child)
                _collect(child)

        _collect(outer)
        self.run_controls.extend([self.btn_rebind, self.btn_retry, self.btn_open])
        self._restyle()
        self._sync_empty_state()
        self._bind_zoom()
        # 启动后按实际窗口尺寸自动定字号（窗口还没真正显示时算不出来）
        # 句柄必须记下来：否则 destroy 前取消不掉，会打出
        # 「invalid command name ..._auto_zoom」的 Tcl 回调错误。
        self._resize_job = self.after(200, self._auto_zoom)

    # ---------- 主题 ----------
    def _restyle(self):
        """把不归 ttk.Style 管的原生控件（Label/Text/Frame）重新上色。"""
        c = ui_theme.colors()
        dark = ui_theme.is_dark()
        self.configure(background=c["bg"])
        self.outer.configure(background=c["bg"])
        # 卡片：原生 Frame 的 highlight 环就是它的 1px 描边
        for card in self.card_widgets:
            card.configure(background=c["surface"],
                           highlightbackground=c["border"],
                           highlightcolor=c["border"])
        self._paint_children(self.outer)

        self.lbl_brand.configure(background=c["bg"], foreground=c["fg"])
        self.lbl_mode.configure(background=c["bg"], foreground=c["faint"])
        self.lbl_progress.configure(background=c["bg"], foreground=c["muted"])
        self.status_bar.configure(background=c["surface2"])
        for w in (self.lbl_status_dot, self.lbl_status, self.lbl_status_right):
            w.configure(background=c["surface2"])
        self.lbl_status_dot.configure(foreground=c["success"])
        self.lbl_status.configure(foreground=c["muted"])
        self.lbl_status_right.configure(foreground=c["faint"])
        self.lbl_pill.configure(background=c["surface"])
        self.btn_adv.configure(background=c["surface"], foreground=c["fg"])
        self.btn_theme.configure(text="浅色" if dark else "深色")
        ui_theme.style_text(self.txt)
        for tag, key in (("info", "fg"), ("ok", "success"),
                         ("warn", "warn"), ("err", "danger"),
                         ("dim", "faint")):
            self.txt.tag_configure(tag, foreground=c[key])
        for tag, key in (("ok", "success"), ("bad", "danger"),
                         ("benign", "faint")):
            self.tree.tag_configure(tag, foreground=c[key])
        self._apply_boxes_state()
        self._update_pill()
        self._sync_empty_state()

    def _paint_children(self, widget):
        """递归给原生 tk.Label / tk.Frame 上色（ttk 控件由 Style 管，跳过）。

        卡片内部的控件底色是 surface，卡片外的是 bg——用父容器的实际背景
        决定，保证嵌套 Frame 的颜色一路传下去。
        """
        c = ui_theme.colors()
        for child in widget.winfo_children():
            cls = child.winfo_class()
            if cls in ("Frame", "Labelframe"):
                parent_bg = self._bg_of(child.master, c)
                try:
                    child.configure(background=parent_bg)
                except tk.TclError:
                    pass
                self._paint_children(child)
            elif cls == "Label":
                parent_bg = self._bg_of(child.master, c)
                try:
                    fg = child.cget("foreground")
                    if fg in (c["success"], c["danger"], c["warn"],
                              c["faint"], c["muted"]):
                        child.configure(background=parent_bg)
                    else:
                        child.configure(background=parent_bg, foreground=c["fg"])
                except tk.TclError:
                    pass
            elif cls == "Text":
                ui_theme.style_text(child)
            else:
                # ttk 控件自身不接受 background，但它的子控件仍可能要上色
                self._paint_children(child)

    @staticmethod
    def _bg_of(widget, c):
        """安全读取父容器背景色；ttk 容器读不到时退回当前主题的 bg。"""
        try:
            return widget.cget("background")
        except (tk.TclError, AttributeError):
            return c["bg"]

    def _toggle_theme(self):
        dark = not ui_theme.is_dark()
        ui_theme.apply_theme(self, dark=dark)
        # 拨动开关的样式名每次都变，必须重新指给所有开关控件
        new_style = ui_theme.switch_style()
        for chk in (self.chk_delete, self.chk_boxes,
                    self.chk_extra, self.chk_rename):
            chk.configure(style=new_style)
        self._restyle()

    # ---------- 界面缩放（自动跟随窗口尺寸 + 手动微调） ----------
    def _on_configure(self, event):
        """窗口尺寸变了就按新尺寸重算字号（带防抖，避免拖动时狂刷）。"""
        if event.widget is not self:
            return
        if getattr(self, "_zooming", False):
            return  # 自己改字号触发的重排，不再递归
        if self._resize_job is not None:
            try:
                self.after_cancel(self._resize_job)
            except (tk.TclError, ValueError):
                pass
        self._resize_job = self.after(180, self._auto_zoom)

    def _auto_zoom(self):
        """按当前窗口尺寸自动定字号。

        自动缩放**必须**夹在 AUTO_SCALE_MIN~MAX 内（不是 FONT_SCALE_*）：
        否则最大化时字号会大到失真。用户的 Ctrl+滚轮 偏移量在此之上叠加，
        叠加后再夹到手动范围。
        """
        self._resize_job = None
        w, h = self.winfo_width(), self.winfo_height()
        if w < 200 or h < 200:
            return  # 窗口尚未真正显示，或正被最小化
        base = ui_theme.scale_for_size(w, h)  # 已含 AUTO_SCALE 夹取
        if self._zoom_offset:
            target = max(ui_theme.FONT_SCALE_MIN,
                         min(ui_theme.FONT_SCALE_MAX,
                             round(base + self._zoom_offset, 2)))
        else:
            target = base
        if abs(target - ui_theme.get_scale()) < 0.02:
            return
        self._apply_scale(target, adjust_window=False)

    def _bind_zoom(self):
        """Ctrl+滚轮 / Ctrl+加号 / Ctrl+减号 / Ctrl+0 手动微调。"""
        self.bind_all("<Control-MouseWheel>", self._on_zoom_wheel)
        self.bind_all("<Control-plus>", lambda e: self._zoom_by(+1))
        self.bind_all("<Control-equal>", lambda e: self._zoom_by(+1))
        self.bind_all("<Control-KP_Add>", lambda e: self._zoom_by(+1))
        self.bind_all("<Control-minus>", lambda e: self._zoom_by(-1))
        self.bind_all("<Control-KP_Subtract>", lambda e: self._zoom_by(-1))
        self.bind_all("<Control-Key-0>", lambda e: self._zoom_reset())

    def _on_zoom_wheel(self, event):
        self._zoom_by(1 if event.delta > 0 else -1)
        return "break"

    def _zoom_by(self, direction: int):
        """手动微调记录为「相对自动值的偏移」，窗口尺寸变了也不会丢。"""
        self._zoom_offset = round(
            self._zoom_offset + ui_theme.FONT_SCALE_STEP * direction, 2)
        # 偏移量本身也要有界，避免连按几十次把状态弄得很怪
        self._zoom_offset = max(-0.3, min(0.6, self._zoom_offset))
        w, h = self.winfo_width(), self.winfo_height()
        base = ui_theme.scale_for_size(w, h) if w > 200 and h > 200 else 1.0
        target = max(ui_theme.FONT_SCALE_MIN,
                     min(ui_theme.FONT_SCALE_MAX,
                         round(base + self._zoom_offset, 2)))
        self._apply_scale(target, adjust_window=False)
        return "break"

    def _zoom_reset(self):
        self._zoom_offset = 0.0
        w, h = self.winfo_width(), self.winfo_height()
        base = ui_theme.scale_for_size(w, h) if w > 200 and h > 200 else 1.0
        self._apply_scale(base, adjust_window=False)
        return "break"

    def _apply_scale(self, scale: float, adjust_window: bool = False):
        """真正应用字号：重建主题 + 字体 + 列宽。"""
        new = ui_theme.set_scale(scale)
        self._zooming = True
        try:
            ui_theme.apply_theme(self, dark=ui_theme.is_dark())
            new_style = ui_theme.switch_style()
            for chk in (self.chk_delete, self.chk_boxes,
                        self.chk_extra, self.chk_rename):
                chk.configure(style=new_style)
            self._restyle()
            if adjust_window:
                self._scale_geometry()
            else:
                self._scale_columns(new)
        finally:
            self._zooming = False
        self.var_status.set(f"界面缩放 {int(round(new * 100))}%")

    def _scale_columns(self, s: float):
        for col, base in (("name", 240), ("status", 96), ("detail", 420)):
            try:
                self.tree.column(col, width=int(base * s))
            except tk.TclError:
                pass

    def _scale_geometry(self):
        """按当前缩放调整窗口尺寸（仅在用户手动缩放时使用）。"""
        s = ui_theme.get_scale()
        want_w = int(ui_theme.AUTO_BASE_W * s)
        want_h = int(ui_theme.AUTO_BASE_H * (1 + (s - 1) * 0.85))
        cur_w, cur_h = self.winfo_width(), self.winfo_height()
        self.geometry(f"{max(cur_w, want_w)}x{max(cur_h, want_h)}")
        self._scale_columns(s)

    def _toggle_advanced(self):
        opening = not self.var_adv_open.get()
        self.var_adv_open.set(opening)
        if opening:
            self.adv_body.pack(fill="x")
            self.btn_adv.configure(text="▾  高级选项")
        else:
            self.adv_body.pack_forget()
            self.btn_adv.configure(text="▸  高级选项")

    def _update_pill(self):
        c = ui_theme.colors()
        if self.var_delete.get():
            self.lbl_pill.configure(text="正式模式",
                                    background=c["danger_soft"],
                                    foreground=c["danger"])
        else:
            self.lbl_pill.configure(text="演练模式",
                                    background=c["success_soft"],
                                    foreground=c["success"])

    def _toggle_show(self):
        self.ent_pwd.config(show="" if self.var_show.get() else "•")

    def _browse(self, var: tk.StringVar):
        init = var.get() or "D:\\"
        path = filedialog.askdirectory(initialdir=init, parent=self)
        if path:
            var.set(path)

    def _browse_7z(self):
        current = self.var_7z.get().strip()
        init = str(Path(current).parent) if current else r"C:\Program Files\7-Zip"
        path = filedialog.askopenfilename(
            title="选择 7z.exe", initialdir=init,
            filetypes=[("7z.exe", "7z.exe"), ("可执行文件", "*.exe")], parent=self)
        if path:
            self.var_7z.set(path)

    def _add_root(self):
        """选一个文件夹追加到「压缩包文件夹」，不覆盖已有内容。"""
        current = engine.split_paths(self.var_roots.get())
        init = current[-1] if current else "D:\\"
        path = filedialog.askdirectory(initialdir=init, parent=self)
        if not path:
            return
        if any(engine.normcase(path) == engine.normcase(p) for p in current):
            return  # 已经在列表里，避免重复
        self.var_roots.set(engine.join_paths(current + [path]))

    def _replace_root(self):
        """重选：用新选的文件夹替换掉当前全部内容（选错时用）。"""
        current = engine.split_paths(self.var_roots.get())
        init = current[0] if current else "D:\\"
        path = filedialog.askdirectory(initialdir=init, parent=self)
        if not path:
            return
        self.var_roots.set(path)

    def _clear_password(self):
        self.var_pwd.set("")
        self.ent_pwd.focus_set()

    def _clear_roots(self):
        self.var_roots.set("")

    def _apply_config(self):
        # 密码：优先读 DPAPI 密文；旧版明文自动迁移为密文（下次保存时落盘）。
        pwd, self._pwd_encrypted = "", False
        enc = self.cfg.get("password_enc", "")
        if enc:
            try:
                pwd = decrypt_password(enc)
                self._pwd_encrypted = True
            except Exception:
                pass  # 下方统一告警；密码框留空等用户重输
        elif self.cfg.get("password"):
            pwd = self.cfg["password"]  # 旧明文配置：读入即用，保存时转密文
        self.var_pwd.set(pwd)
        if enc and not self._pwd_encrypted:
            # 直接追加而不是 after(0)：保证启动日志里一定看得到这条警告。
            self._append_line("保存的密码无法解密（可能换了 Windows 账号或机器），"
                              "请重新输入。", "warn")
        # 老配置把两个文件夹分开存；合并成一个字段时直接拼起来，用户不用重填。
        roots = engine.split_paths(self.cfg.get("folder_roots", ""))
        if not roots:
            roots = (engine.split_paths(self.cfg.get("folder_small", ""))
                     + engine.split_paths(self.cfg.get("folder_split", "")))
        seen, merged = set(), []
        for p in roots:
            key = engine.normcase(p)
            if key not in seen:
                seen.add(key)
                merged.append(p)
        self.var_roots.set(engine.join_paths(merged))
        self.var_out.set(self.cfg.get("folder_out", ""))
        self.var_remember.set(self.cfg.get("remember_password", True))
        self.var_delete.set(self.cfg.get("delete_original", False))
        self.var_boxes.set(self.cfg.get("clean_empty_boxes", False))
        self.var_extra.set(self.cfg.get("extra_formats", False))
        self.var_rename.set(self.cfg.get("conflict_rename", False))
        self.var_7z.set(self.cfg.get("sevenzip_path", ""))
        self._apply_boxes_state()
        # P2-4：把 load_config 收集到的字段级告警显式说出来（字段已各自回退默认值）。
        for note in _CONFEG_WARNINGS:
            self._append_line(note, "warn")
        self._warn_missing_paths(merged, self.cfg.get("folder_out", "") or "")

    def _warn_missing_paths(self, roots: list[str], out_dir: str) -> None:
        """v5.0：记住的路径已不存在时给出提示，但不清空。

        打包发出去的工具在别人机器上是「全新配置」，正常情况下不会触发；
        这条主要是防两种真实场景：换机器时把 config.json 一起带过去、
        或用户把外接硬盘拔了。清空是错的——盘插回来就该继续用。
        """
        missing = [p for p in roots if p and not Path(p).is_dir()]
        if out_dir and not Path(out_dir) == Path("") and Path(out_dir).exists() \
                and not Path(out_dir).is_dir():
            missing.append(out_dir)
        if not missing:
            return
        self._append_line("之前记住的文件夹现在不存在：" + "；".join(missing), "warn")
        self._append_line("请重新选择压缩包文件夹（接上移动硬盘或改好路径后即可正常使用）。", "warn")

    def _save_config(self, notify: bool = False) -> bool:
        pwd = self.var_pwd.get() if self.var_remember.get() else ""
        enc, plain = "", ""
        if pwd:
            try:
                enc = encrypt_password(pwd)
            except Exception:
                # DPAPI 不可用（极罕见）：退回明文并明确告知，绝不静默。
                plain = pwd
                self._append_line("密码加密失败，本次以明文保存（与旧版相同）。", "warn")
        self.cfg.update({
            "password": plain,
            "password_enc": enc,
            "folder_roots": engine.join_paths(
                engine.split_paths(self.var_roots.get())),
            "folder_out": self.var_out.get().strip(),
            "remember_password": self.var_remember.get(),
            "delete_original": self.var_delete.get(),
            "clean_empty_boxes": self.var_boxes.get(),
            "extra_formats": self.var_extra.get(),
            "conflict_rename": self.var_rename.get(),
            "sevenzip_path": self.var_7z.get().strip(),
            "dark_theme": ui_theme.is_dark(),
            "zoom_offset": round(self._zoom_offset, 2),
        })
        # 旧的分离字段不再写入，避免下次启动又被拼回来。
        self.cfg.pop("folder_small", None)
        self.cfg.pop("folder_split", None)
        try:
            save_config(self.cfg)
            return True
        except OSError as exc:
            if notify:
                # 关窗/开始运行时的保存失败不该再弹模态框打断用户：关窗场景下
                # 弹窗会挡住关闭动作，看起来像「关不掉还报错」。改为写日志一行，
                # 返回 False 让调用方继续正常关闭。
                try:
                    self._append_line(f"配置保存失败（本次设置未记住）：{exc}", "warn")
                except Exception:
                    pass
            return False

    def _remember_changed(self):
        if not self.var_remember.get():
            self._save_config(notify=True)

    def _mode_changed(self):
        if self.worker and self.worker.is_alive():
            return
        self._apply_boxes_state()
        self._update_pill()
        self._append_mode_line()

    def _apply_boxes_state(self):
        # 「清掉下载子文件夹」只在自动删除模式下有意义，跟着删除开关一起启用/禁用。
        state = "normal" if self.var_delete.get() else "disabled"
        self.chk_boxes.config(state=state)
        self._update_pill()

    def _set_controls_enabled(self, enabled: bool):
        """通配开关：把「运行中要禁用」的控件统一设成 enabled/disabled。

        停止按钮的状态绝不能跟着它走——它由 _sync_run_controls 按运行状态
        单独决定（运行中 normal、空闲 disabled、已请求停止后 disabled）。
        """
        state = "normal" if enabled else "disabled"
        for control in self.__dict__.get("run_controls", []):
            if control in (self.__dict__.get("btn_start"),
                           self.__dict__.get("btn_stop")):
                continue
            control.config(state=state)
        if enabled:
            # 重新启用后按当前模式恢复「清理空文件夹」的可用状态。
            self._apply_boxes_state()

    def _set_widget_state(self, name: str, state: str) -> None:
        """按控件名设置 state；控件可能是真实 Tk、mock 或 None（无显示环境测试）。

        只用 __dict__ 取属性，避免在 App.__new__ 出来的实例上触发 Tk 的
        __getattr__ 递归。Tk 对该 state 不接受（如 Label 之类）时静默跳过。
        """
        w = self.__dict__.get(name)
        if w is None:
            return
        if callable(getattr(w, "config", None)):
            try:
                w.config(state=state)
                return
            except (tk.TclError, TypeError, AttributeError):
                pass
        if isinstance(w, dict):
            w["state"] = state

    def _sync_run_controls(self) -> None:
        """P1-2：运行控件状态的唯一入口（空闲/运行/已请求停止三态）。

        · 空闲：开始 normal、停止 disabled、其余按模式恢复；
        · 运行：开始 disabled、停止 normal（可点击）、其余 disabled；
        · 已请求停止（stop_event 置位）：停止 disabled（防重复点击），其余仍 disabled。
        空状态里的「开始解压」按钮同样在这里被管理，避免动态创建后状态不一致。
        """
        worker = self.__dict__.get("worker")
        running = bool(worker and worker.is_alive())
        stop_event = self.__dict__.get("stop_event")
        stopping = bool(stop_event.is_set()) if stop_event is not None else False
        self._set_widget_state("btn_start", "disabled" if running else "normal")
        self._set_widget_state(
            "btn_stop", "normal" if (running and not stopping) else "disabled")
        self._set_widget_state("btn_empty_start",
                               "disabled" if running else "normal")
        self._set_controls_enabled(not running)

    def _shutdown_callbacks(self) -> None:
        """destroy 前统一取消所有 after 定时器，避免回调打到已销毁的控件。

        P3-2（强化）：不只取消已知的两个句柄——直接问 Tcl「还有哪些 after 作业」，
        逐个取消。真实 App 在构造期就排了 _poll / _auto_zoom，某些路径下句柄
        可能已被覆盖（例如 _on_configure 重新排 _resize_job），只按句柄取消会
        漏掉孤儿作业，destroy 后它们触发就成了「invalid command name ..._poll」。
        """
        # 1) 先按已知句柄取消（正常路径，最快）。
        for job in (self.__dict__.get("_poll_job"),
                    self.__dict__.get("_resize_job")):
            if job is None:
                continue
            try:
                self.after_cancel(job)
            except (tk.TclError, ValueError):
                pass
        # 2) 再把 Tcl 里仍然排队的 after 作业全部取消（兜底，覆盖被覆盖的句柄）。
        #    用 __dict__ 取 tk：App.__new__ 出来的无显示环境实例没有真实解释器，
        #    直接 self.tk 会触发 tkinter 的 __getattr__ 递归。
        #    注意：Tcl 的 `after info` 返回的是 tuple（不是空格分隔的字符串）。
        tkobj = self.__dict__.get("tk")
        pending = ()
        if tkobj is not None:
            try:
                pending = tkobj.call("after", "info")
            except (tk.TclError, AttributeError):
                pending = ()
        if isinstance(pending, str):
            pending = pending.split()
        for job in (pending or ()):
            try:
                self.after_cancel(job)
            except (tk.TclError, ValueError, AttributeError):
                pass
        self._poll_job = None
        self._resize_job = None

    def _on_close(self):
        if self.worker and self.worker.is_alive():
            if self.close_pending:
                return
            if not messagebox.askyesno(
                    "批量解压助手",
                    "当前任务仍在运行。停止会中断正在进行的 7z 操作（原包保留），"
                    "确定停止并关闭吗？",
                    parent=self):
                return
            self._save_config(notify=True)
            self.close_pending = True
            self._stop()
            self.var_progress.set("正在停止，完成后关闭…")
            return
        self._save_config(notify=True)
        self._closing = True
        self._shutdown_callbacks()
        self.destroy()

    def _env_report(self):
        self._append_line(f"运行目录：{engine.APP_DIR}", "dim")
        custom = self.var_7z.get().strip()
        # v5.0：exe 版先释放内嵌的 7-Zip（源码版无动作，仍走系统安装路径）。
        if not custom:
            engine.ensure_bundled_7z()
        sevenzip = engine.find_7z(custom)
        if sevenzip:
            tag = "自带 7-Zip" if engine.normcase(sevenzip).startswith(
                engine.normcase(engine._bundled_dir())) else "7-Zip"
            self._append_line(f"解压引擎就绪（{tag}）：{sevenzip}", "ok")
            self.var_status.set("就绪 · 7-Zip 已就绪")
        elif custom:
            self._append_line(f"自定义 7z 路径无效：{custom}", "err")
            self.var_status.set("未找到可用的 7-Zip")
        else:
            self._append_line("未找到 7-Zip（7z.exe）：自带释放失败，"
                              "请指定「7z 路径」或安装 7-Zip。", "err")
            self.var_status.set("未找到 7-Zip")
        self._append_mode_line()

    def _append_mode_line(self):
        if self.var_delete.get():
            self.lbl_mode.configure(text="正式模式", foreground=ui_theme.colors()["danger"])
            self._append_line("当前为正式模式：解压校验通过后会删除原压缩包。", "warn")
        else:
            self.lbl_mode.configure(text="演练模式", foreground=ui_theme.colors()["faint"])
            self._append_line("当前为演练模式（只解压不删除），确认结果无误后再勾选自动删除。",
                              "dim")

    # ---------- 日志区 ----------
    def _append_line(self, text: str, tag: str = "info") -> None:
        self.txt.config(state="normal")
        self.txt.insert("end", text + "\n", tag)
        # 界面只留最近 GUI_LOG_KEEP_LINES 行，长任务不卡；完整日志在 logs\ 落盘。
        excess = int(self.txt.index("end-1c").split(".")[0]) - GUI_LOG_KEEP_LINES
        if excess > 0:
            self.txt.delete("1.0", f"{excess + 1}.0")
        self.txt.see("end")
        self.txt.config(state="disabled")

    # ---------- 本轮结果面板 ----------
    def _result_tag(self, r: dict) -> str:
        if r["status"] == "ok":
            return "ok"
        return "bad" if r["meta"].get("retriable") else "benign"

    @staticmethod
    def _status_label(status: str, meta: dict) -> str:
        """把引擎状态码翻成中文标签（结果表「状态」列显示用）。"""
        if status == "ok":
            return "✓ 成功"
        if status == "partial":
            return "⚠ 需处理"
        return "⚠ 需处理" if meta.get("retriable") else "○ 跳过"

    def _add_result(self, name: str, status: str, detail: str, meta: dict) -> None:
        r = {"name": name, "status": status, "detail": detail, "meta": meta}
        self.results.append(r)
        self.notebook.tab(1, text=f"本轮结果 ({len(self.results)})")
        if self._filter_matches(r):
            self._row_iid += 1
            self.tree.insert("", "end", iid=str(self._row_iid),
                             values=(name, self._status_label(status, meta), detail),
                             tags=(self._result_tag(r),))
        self._sync_empty_state()
        self._update_result_buttons()

    def _filter_matches(self, r: dict) -> bool:
        f = self.var_filter.get()
        if f == "需处理":
            return bool(r["meta"].get("retriable"))
        if f == "成功":
            return r["status"] == "ok"
        if f == "跳过":
            return r["status"] == "skip"
        return True

    def _refresh_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self._row_iid = 0
        for r in self.results:
            if self._filter_matches(r):
                self._row_iid += 1
                self.tree.insert(
                    "", "end", iid=str(self._row_iid),
                    values=(r["name"], self._status_label(r["status"], r["meta"]),
                            r["detail"]),
                    tags=(self._result_tag(r),))
        self._sync_empty_state()
        self._update_result_buttons()

    def _sync_empty_state(self) -> None:
        """结果表与空状态占位互斥：本轮无任何结果时显示引导占位。"""
        if self.results:
            self.empty_frame.pack_forget()
            self.tree_wrap.pack(fill="both", expand=True)
        else:
            self.tree_wrap.pack_forget()
            self.empty_frame.pack(fill="both", expand=True)
            self._build_empty_state()

    def _build_empty_state(self) -> None:
        self.btn_empty_start = None  # 即将重建子控件，旧引用先作废
        for w in self.empty_frame.winfo_children():
            w.destroy()
        c = ui_theme.colors()
        self.empty_frame.configure(background=c["surface"])
        wrap = tk.Frame(self.empty_frame, background=c["surface"])
        wrap.pack(expand=True)
        tk.Label(wrap, text="▤", font=("Microsoft YaHei UI", 22),
                 background=c["surface"], foreground=c["faint"]).pack()
        tk.Label(wrap, text="尚未运行", font=("Microsoft YaHei UI", 10, "bold"),
                 background=c["surface"], foreground=c["fg"]).pack(pady=(8, 4))
        tk.Label(wrap, text="填好密码和文件夹后点「开始解压」，\n每个任务的结果会列在这里。",
                 font=ui_theme.FONT_SMALL, background=c["surface"],
                 foreground=c["muted"], justify="center").pack()
        self.btn_empty_start = ttk.Button(
            wrap, text="▶  开始解压", style="Primary.TButton", command=self._start)
        self.btn_empty_start.pack(pady=(12, 0))
        # P3-1：空状态按钮动态创建后立刻套用当前运行状态，避免运行时仍可点。
        try:
            self.btn_empty_start.config(
                state="disabled" if (self.worker and self.worker.is_alive()) else "normal")
        except tk.TclError:
            pass

    def _clear_results(self) -> None:
        self.results = []
        self.tree.delete(*self.tree.get_children())
        self._row_iid = 0
        self.notebook.tab(1, text="本轮结果")
        self._sync_empty_state()
        self._update_result_buttons()

    def _update_result_buttons(self) -> None:
        running = bool(self.worker and self.worker.is_alive())
        has_bad = any(r["meta"].get("retriable") for r in self.results)
        has_rows = bool(self.tree.get_children())
        self.btn_retry.config(
            state="normal" if has_bad and not running else "disabled")
        self.btn_open.config(
            state="normal" if has_rows and not running else "disabled")

    def _selected_result(self) -> dict | None:
        sel = self.tree.selection()
        if not sel:
            return None
        # 用行 iid 反查：iid 就是 results 的下标+1（筛选后重建过，按 iid 对应）
        try:
            idx = int(sel[0]) - 1
        except (TypeError, ValueError):
            return None
        visible = [r for r in self.results if self._filter_matches(r)]
        if 0 <= idx < len(visible):
            return visible[idx]
        return None

    def _open_result_location(self) -> None:
        r = self._selected_result()
        if r is None:
            return
        target = r["meta"].get("target") or ""
        archive = r["meta"].get("archive") or ""
        if target and Path(target).is_dir():
            path = target
        elif archive and Path(archive).parent.is_dir():
            path = str(Path(archive).parent)
        else:
            messagebox.showinfo("批量解压助手",
                                "结果目录和原包位置都已不存在。", parent=self)
            return
        try:
            os.startfile(path)
        except OSError as exc:
            messagebox.showerror("批量解压助手", f"无法打开：{path}\n{exc}",
                                 parent=self)

    def _retry_failed(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        paths = list(dict.fromkeys(
            r["meta"].get("archive", "") for r in self.results
            if r["meta"].get("retriable") and r["meta"].get("archive")))
        if not paths:
            return
        preview = "\n".join(Path(p).name for p in paths[:5])
        more = f"\n…等共 {len(paths)} 项" if len(paths) > 5 else ""
        mode_note = ("重试同样遵守当前模式：" +
                     ("解压校验通过后会删除原包。" if self.var_delete.get()
                      else "演练模式，只解压不删除。"))
        if not messagebox.askyesno(
                "批量解压助手",
                f"将重试以下 {len(paths)} 个未成功/部分完成的任务：\n{preview}{more}\n\n"
                + mode_note + "\n确定继续吗？", parent=self):
            return
        self._begin_run(only_paths=paths)

    # ---------- 结果搬家重绑定 ----------
    def _rebind(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        init = self.var_out.get().strip() or "D:\\"
        folder = filedialog.askdirectory(
            title="选择结果现在所在的文件夹（在其下最多找 3 层）",
            initialdir=init, parent=self)
        if not folder:
            return
        self.stop_event.clear()
        self.var_progress.set("正在查找搬走的解压结果…")
        self._append_line("=" * 60, "info")
        self._append_line(f"结果搬家：在 {folder} 下按同名 + 内容摘要查找候选…", "info")
        self.worker = threading.Thread(target=self._rebind_work,
                                       args=(folder,), daemon=True)
        self.worker.start()
        self._sync_run_controls()

    def _rebind_work(self, folder: str) -> None:
        reporter = GuiReporter(self.q)
        try:
            try:
                lock = engine.acquire_run_lock()
            except RuntimeError as exc:
                reporter.line(str(exc), "err")
                reporter.done("结果搬家未执行。", {"outcome": "failed"})
                return
            try:
                state = engine.load_state()
                candidates = engine.scan_rebind_candidates(
                    state, Path(folder), stop_check=self.stop_event.is_set)
                self.q.put(("rebind_candidates", (state, candidates)))
            finally:
                engine.release_run_lock(lock)
        except Exception:
            reporter.line("程序异常：\n" + traceback.format_exc(limit=5), "err")
            reporter.done("结果搬家异常结束。", {"outcome": "failed"})

    def _rebind_confirm(self, state: dict, candidates: list[dict]) -> None:
        if not candidates:
            self._append_line("没有找到可重新绑定的结果（没有失效记录，或新位置下"
                              "没有同名且内容一致的文件夹）。", "warn")
            return
        preview = "\n".join(f"· {c['name']}" for c in candidates[:8])
        more = f"\n…等共 {len(candidates)} 条" if len(candidates) > 8 else ""
        if messagebox.askyesno(
                "批量解压助手",
                f"找到 {len(candidates)} 条内容完全一致的解压结果：\n{preview}{more}\n\n"
                "把记录指向新位置？（只更新记录，不移动任何文件）", parent=self):
            log = engine.RunLogger(GuiReporter(self.q))
            n = engine.apply_rebind(state, candidates, log)
            if n:
                self._append_line(f"已重新绑定 {n} 条记录，下轮运行将直接识别新位置。",
                                  "ok")
            else:
                self._append_line("重新绑定未生效（保存失败，详见日志）。", "warn")
        else:
            self._append_line("已取消重新绑定，记录未改动。", "info")

    # ---------- 运行 ----------
    def _start(self):
        self._begin_run()

    def _begin_run(self, only_paths: list[str] | None = None):
        if self.worker and self.worker.is_alive():
            return
        pwd = self.var_pwd.get()
        if '"' in pwd:
            messagebox.showwarning(
                "批量解压助手",
                "密码里含有英文双引号，7-Zip 命令行无法正确传递。\n"
                "请改用不含双引号的密码后重试。", parent=self)
            return
        folders = engine.split_paths(self.var_roots.get())
        if not folders:
            messagebox.showwarning("批量解压助手", "请至少填写一个压缩包文件夹。", parent=self)
            return
        for p in folders:
            if not Path(p).is_dir():
                messagebox.showwarning(
                    "批量解压助手",
                    f"文件夹不存在：\n{p}\n\n（多个文件夹请用分号隔开）", parent=self)
                return
        out_dir = self.var_out.get().strip()
        if out_dir:
            out_path = Path(out_dir)
            # 目录不存在不用拦：引擎会用 mkdir(parents=True) 建好多层目录，
            # 真正建不出来（权限/盘符错误）时引擎会报启动失败。
            if out_path.exists() and not out_path.is_dir():
                messagebox.showwarning("批量解压助手",
                                       f"输出位置已存在但不是文件夹：\n{out_dir}", parent=self)
                return
            for p in folders:
                try:
                    if engine.normcase(out_path.resolve()) == engine.normcase(Path(p).resolve()):
                        messagebox.showwarning(
                            "批量解压助手",
                            "输出文件夹不能和压缩包文件夹完全相同，\n"
                            "否则结果会散落在压缩包中间。请换一个位置。", parent=self)
                        return
                except OSError:
                    pass
        custom_7z = self.var_7z.get().strip()
        if not custom_7z:
            engine.ensure_bundled_7z()  # exe 版首次点击时兜底释放；源码版无动作
        if not engine.find_7z(custom_7z):
            msg = (f"自定义 7z 路径不存在或不是文件：\n{custom_7z}" if custom_7z
                   else "未找到 7-Zip（7z.exe）：自带引擎释放失败。\n"
                        "请点「浏览…」指定 7z 路径，或安装 7-Zip 后重试。")
            messagebox.showerror("批量解压助手", msg, parent=self)
            return
        if self.var_delete.get() and not messagebox.askyesno(
                "批量解压助手",
                "已勾选「自动删除原压缩包」。\n\n"
                "原包只在校验全部通过后删除，删除后无法恢复。\n"
                + ("同时会一并清掉删完原包后已空了的下载子文件夹。\n"
                   if self.var_boxes.get() else "")
                + ("同名冲突将自动改名为 名__2/名__3…，不再跳过。\n"
                   if self.var_rename.get() else "")
                + "确定继续吗？",
                parent=self):
            return
        self._save_config(notify=True)
        delete = self.var_delete.get()
        clean_boxes = self.var_boxes.get()
        self.stop_event.clear()
        self.done_count = 0
        self.total_count = 0
        self.close_pending = False
        self._clear_results()
        self.progress_bar.config(value=0)
        self.var_progress.set("扫描中…")
        self._append_line("=" * 60, "info")
        # 仅向工作线程传递普通 Python 值，禁止跨线程访问 Tk 对象。
        self.worker = threading.Thread(target=self._work,
                                       args=(folders, pwd, delete,
                                             out_dir or None, clean_boxes,
                                             only_paths, self.var_extra.get(),
                                             self.var_rename.get(), custom_7z),
                                       daemon=True)
        self.worker.start()
        self._sync_run_controls()

    def _work(self, folders: list[str], password: str, delete: bool,
              out_dir: str | None = None, clean_boxes: bool = False,
              only_paths: list[str] | None = None,
              extra_formats: bool = False, conflict_rename: bool = False,
              sevenzip_path: str = ""):
        reporter = GuiReporter(self.q)
        try:
            engine.run_scan([Path(p) for p in folders], password, delete,
                            self.stop_event.is_set, reporter,
                            output_dir=Path(out_dir) if out_dir else None,
                            clean_boxes=clean_boxes, only_paths=only_paths,
                            extra_formats=extra_formats,
                            conflict_rename=conflict_rename,
                            sevenzip_path=sevenzip_path)
        except Exception:
            reporter.line("程序异常：\n" + traceback.format_exc(limit=5), "err")
            reporter.done("异常结束，请把日志发给维护者。", {"outcome": "failed"})

    def _stop(self):
        # 关窗宽限期从「第一次」请求停止算起：先点了停止、过一阵才关窗口时，worker
        # 早已被要求停下，不该从头再等。stop_event 每轮开始都会 clear，时刻不会串到下一轮。
        if not self.stop_event.is_set():
            self._stop_requested_at = time.monotonic()
        self.stop_event.set()
        self._append_line("已请求停止：正在进行的 7z 操作会被中断，原包保留。", "warn")
        # P1-2：停止按钮立即置灰（防重复点击），其余控件维持禁用直到真正收尾。
        self._sync_run_controls()

    def _poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "line":
                    tag, text = payload
                    self._append_line(text, tag)
                elif kind == "start":
                    # P2-1：载荷是 (job_id, 显示文本)；兼容只有名字的旧形态。
                    if isinstance(payload, tuple):
                        self.__dict__["current_job_id"], display = payload
                    else:
                        self.__dict__["current_job_id"], display = payload, payload
                    self.current_name = display
                    self.var_progress.set(f"正在处理 {display}")
                elif kind == "pct":
                    job_id, percent = payload
                    base = f"进度 {self.done_count}/{self.total_count or '?'}"
                    # 按稳定身份比对（绝不用显示文本），百分比才会真正刷新。
                    if job_id == self.__dict__.get("current_job_id"):
                        self.var_progress.set(f"{base} · 当前 {percent}%")
                elif kind == "total":
                    self.total_count = payload
                    self.progress_bar.config(maximum=max(1, payload), value=0)
                elif kind == "end":
                    name, status, detail, meta = payload
                    self.done_count += 1
                    self.progress_bar.config(value=self.done_count)
                    self.var_progress.set(f"进度 {self.done_count}/{self.total_count or '?'}")
                    tag = "ok" if status == "ok" else "warn"
                    self._append_line(f"[{status}] {detail}", tag)
                    self._add_result(name, status, detail, meta)
                    self.var_status_right.set(
                        f"{self.done_count} / {self.total_count or '?'}")
                elif kind == "rebind_candidates":
                    state, candidates = payload
                    self._rebind_confirm(state, candidates)
                elif kind == "done":
                    summary, result = payload
                    self._append_line(summary, "dim")
                    outcome = result.get("outcome", "finished")
                    labels = {"finished": "完成", "stopped": "已停止", "failed": "异常结束"}
                    label = labels.get(outcome, "完成")
                    if result.get("partial"):
                        label += f"（{result['partial']} 项需人工处理）"
                    self.var_progress.set(label)
                    self.var_status.set(f"{label} · 本轮结束")
        except queue.Empty:
            pass
        run_active = self.worker and self.worker.is_alive()
        asked = self.__dict__.get("_stop_requested_at")
        if (run_active and self.__dict__.get("close_pending") and asked is not None
                and time.monotonic() - asked > CLOSE_FORCE_AFTER_S):
            # 用户已确认关闭，worker 却迟迟不退出（7z 被挂起时停止路径会卡在
            # _terminate / proc.wait 上）。不再等：worker 是 daemon 线程、state 为
            # 原子写，放它随进程退出是安全的；再等下去用户只能强杀进程。
            # 先把本程序自己启动的 7z 结束掉，否则它会成为孤儿进程继续写暂存目录。
            # 只结束登记过的 pid（engine 内部维护），不按映像名批量杀。
            try:
                killed = engine.kill_active_7z()
            except Exception:
                killed = []  # 清理是尽力而为：无论如何都要让窗口关掉
            self._append_line(
                f"已请求停止超过 {CLOSE_FORCE_AFTER_S} 秒，后台任务仍未退出"
                "（7z 可能被杀毒软件挂起），不再等待，直接关闭窗口。"
                + (f"已结束遗留的 7z 进程：{'、'.join(killed)}。" if killed else ""),
                "warn")
            run_active = False  # 按「已退出」处理，走下面同一条关闭路径
        if not run_active:
            if self.__dict__.get("close_pending"):
                self.__dict__["_closing"] = True
                self._shutdown_callbacks()
                self.destroy()
                return
            # 收尾：按运行状态统一复位（开始可点、停止禁用、其余恢复）。
            self._sync_run_controls()
            # 重试/打开按钮的可用性取决于本轮结果，收尾时统一刷新。
            self._update_result_buttons()
        if not self.__dict__.get("_closing"):
            self._poll_job = self.after(120, self._poll)


if __name__ == "__main__":
    _enable_dpi_awareness()
    App().mainloop()
