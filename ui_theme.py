# -*- coding: utf-8 -*-
"""批量解压助手 —— 界面主题（v4.3）。

零第三方依赖：只基于标准库 tkinter/ttk，在 clam 主题上重建一套 Fluent 风格。
对外只暴露 apply_theme(root) 与几个绘制辅助函数；不改动任何控件类
（TEntry / TButton / TCheckbutton 等原样使用），因此既有回归测试继续有效。
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

# ---------------------------------------------------------------- 调色板
# 浅色（默认）。语义色与日志区保持一致，主色只用于主操作与选中态。
LIGHT = {
    "bg": "#f3f3f3",
    "surface": "#ffffff",
    "surface2": "#fafafa",
    "fg": "#1a1a1a",
    "muted": "#6b6b6b",
    "faint": "#9a9a9a",
    "border": "#e3e3e3",
    "border_strong": "#d0d0d0",
    "accent": "#2f6feb",
    "accent_hover": "#2559c9",
    "accent_soft": "#e8f0fe",
    "success": "#1a7f37",
    "success_soft": "#e6f4ea",
    "warn": "#b26a00",
    "warn_soft": "#fdf3e3",
    "danger": "#c62828",
    "danger_soft": "#fdecea",
    "on_accent": "#ffffff",
    # 按钮专用色：与卡片 surface 拉开层次，避免「白底白卡」的扁平感
    "button_bg": "#f7f8fa",
    "button_bg_hover": "#eef1f6",
    "button_bg_press": "#e3e8f0",
    "button_border": "#c9cfd8",
    "accent_press": "#1f4dbb",
}

DARK = {
    "bg": "#1b1b1f",
    "surface": "#26262b",
    "surface2": "#2d2d33",
    "fg": "#f0f0f0",
    "muted": "#a8a8b0",
    "faint": "#7a7a82",
    "border": "#3a3a41",
    "border_strong": "#4a4a52",
    "accent": "#4c8dff",
    "accent_hover": "#6ba0ff",
    "accent_soft": "#1c2a44",
    "success": "#4ec97a",
    "success_soft": "#16281c",
    "warn": "#e0a030",
    "warn_soft": "#2e2410",
    "danger": "#f07070",
    "danger_soft": "#331a1a",
        "on_accent": "#ffffff",
    # 深色下按钮底色略亮于卡片，同样为了拉开层次
    "button_bg": "#33333a",
    "button_bg_hover": "#3d3d46",
    "button_bg_press": "#2a2a31",
    "button_border": "#4a4a54",
    "accent_press": "#3a72d8",
}

FONT_UI = ("Microsoft YaHei UI", 9)
FONT_UI_BOLD = ("Microsoft YaHei UI", 9, "bold")
FONT_TITLE = ("Microsoft YaHei UI", 10, "bold")
FONT_SMALL = ("Microsoft YaHei UI", 8)
FONT_MONO = ("Consolas", 9)

# 基准字号（pt）。界面整体缩放 = 基准 × scale。
BASE_SIZES = {"ui": 13, "title": 14, "small": 12, "mono": 13}
# 自动缩放的范围：这是「窗口自适应」的硬边界，与手动 Ctrl+滚轮 的范围分开。
# 自动缩放必须收敛——否则窗口最大化时字号会大到失真（v4.5 的教训）。
AUTO_SCALE_MIN = 0.95
AUTO_SCALE_MAX = 1.20
# 手动微调（Ctrl+滚轮）的额外范围，允许用户临时越过自动范围。
FONT_SCALE_MIN = 0.85
FONT_SCALE_MAX = 1.80
FONT_SCALE_STEP = 0.05
# 自动缩放的基准窗口尺寸 + 压平指数。
# 指数取 0.3（v4.5 用过 0.75，太激进）：窗口再大，字号也只温和放大
# 15% 左右，符合 VS Code / 资源管理器这类主流桌面软件的观感。
AUTO_BASE_W = 960
AUTO_BASE_H = 680
AUTO_EXPONENT = 0.3
_current_scale = 1.0
_named_fonts: dict = {}


def _px_size(pt: float) -> int:
    """pt → 负值像素尺寸。

    负值让 Tk 按像素而非磅处理，这样缩放是线性的、可预期；
    正数磅值会随 tk scaling 再放大一次，容易双重放大。
    """
    return -int(round(pt * 4 / 3 * _current_scale))


def _apply_fonts(root: tk.Misc) -> None:
    """重建命名字体并把模块级字体常量指向它们。

    用 Tk 命名字体（tkinter.font.Font）而不是裸元组：命名字体改名后
    所有引用它的控件会立即重排，无需遍历控件树逐个 configure。
    """
    global FONT_UI, FONT_UI_BOLD, FONT_TITLE, FONT_SMALL, FONT_MONO
    from tkinter import font as tkfont
    family = "Microsoft YaHei UI"
    specs = {
        "ui": (family, _px_size(BASE_SIZES["ui"]), "normal"),
        "ui_bold": (family, _px_size(BASE_SIZES["ui"]), "bold"),
        "title": (family, _px_size(BASE_SIZES["title"]), "bold"),
        "small": (family, _px_size(BASE_SIZES["small"]), "normal"),
        "mono": ("Consolas", _px_size(BASE_SIZES["mono"]), "normal"),
    }
    # 字体对象按 root 隔离：模块级缓存会在测试连续创建多个 Tk() 时
    # 把上一个解释器的字体对象带过来，导致字号改不动。
    cache = getattr(root, "_theme_fonts", None)
    if cache is None:
        cache = {}
        try:
            root._theme_fonts = cache
        except (AttributeError, tk.TclError):
            pass
    for key, (fam, size, weight) in specs.items():
        name = f"AppFont_{key}"
        if key in cache:
            try:
                cache[key].configure(family=fam, size=size, weight=weight)
                continue
            except tk.TclError:
                pass
        try:
            cache[key] = tkfont.Font(root=root, name=name, family=fam,
                                     size=size, weight=weight)
        except tk.TclError:
            # 同名已存在（同一解释器内二次调用）：按名字取回再改属性
            cache[key] = tkfont.Font(root=root, name=name)
            cache[key].configure(family=fam, size=size, weight=weight)
    _named_fonts.clear()
    _named_fonts.update(cache)
    FONT_UI = cache["ui"]
    FONT_UI_BOLD = cache["ui_bold"]
    FONT_TITLE = cache["title"]
    FONT_SMALL = cache["small"]
    FONT_MONO = cache["mono"]

    # ttk.Entry / Text 等控件不认 style 里的 font 配置（实测 -font 仍是
    # TkTextFont 的 9pt），必须直接改 Tk 内置命名字体。否则输入框里的字
    # 会比外面的标签/按钮小一号——这是「框内字体偏小」的根因。
    try:
        for tkname in ("TkTextFont", "TkDefaultFont", "TkMenuFont",
                       "TkHeadingFont", "TkIconFont", "TkSmallCaptionFont"):
            tkfont.nametofont(tkname).configure(
                family=family, size=_px_size(BASE_SIZES["ui"]), weight="normal")
    except (tk.TclError, KeyError):
        pass


def get_scale() -> float:
    return _current_scale


def set_scale(scale: float) -> float:
    """设定缩放比例并夹到允许范围；返回实际生效值。调用方随后须
    apply_theme() 重建样式与字体。"""
    global _current_scale
    _current_scale = max(FONT_SCALE_MIN, min(FONT_SCALE_MAX, round(scale, 2)))
    return _current_scale


def scale_for_size(width: int, height: int) -> float:
    """按窗口尺寸算字号倍数（自动缩放，范围严格夹在 AUTO_SCALE_MIN~MAX）。

    取宽、高比例的较小者（保证内容放得下），再按 AUTO_EXPONENT 压平。
    0.3 次幂的曲线：960×680 基准为 1.00，1920×1080 约 1.15，2K 触到 1.20
    上限。这样小窗口字不会太小、大窗口 UI 不会大到失真。
    """
    if width <= 0 or height <= 0:
        return 1.0
    rw = width / AUTO_BASE_W
    rh = height / AUTO_BASE_H
    raw = min(rw, rh) ** AUTO_EXPONENT
    return max(AUTO_SCALE_MIN, min(AUTO_SCALE_MAX, round(raw, 2)))

_current: dict = dict(LIGHT)


def colors() -> dict:
    """当前生效的调色板（供界面代码取色）。"""
    return _current


def is_dark() -> bool:
    return _current is DARK


# ---------------------------------------------------------------- 开关图片
def _switch_images(master: tk.Misc, height: int = 22, pad: int = 3):
    """生成开关的四种状态图片（关/开 × 正常/禁用）。

    逐行计算圆角轨道的左右边界后画水平线，不设色的像素保持透明——
    这样开关叠在任何卡片背景上都自然，不会露出方块。
    master 必须显式传入：测试会连续创建多个 Tk()，而 PhotoImage 默认
    绑到 _default_root（可能已被销毁），那样图片会落在失效的解释器里。
    """
    c = _current
    r = height / 2
    width = int(round(height * 1.85))
    knob_r = r - pad
    images = {}

    def make(on: bool, enabled: bool) -> tk.PhotoImage:
        img = tk.PhotoImage(master=master, width=width, height=height)
        track = (c["accent"] if enabled else c["border_strong"]) if on \
            else (c["border_strong"] if enabled else c["border"])
        knob = c["on_accent"] if enabled else c["surface2"]
        # 轨道：逐行画
        for y in range(height):
            cy = y + 0.5
            dy = abs(cy - r)
            if dy > r:
                continue
            dx = (r * r - dy * dy) ** 0.5
            x0 = int(round(r - dx))
            x1 = int(round(width - r + dx))
            if x1 > x0:
                img.put(track, to=(x0, y, x1, y + 1))
        # 滑块：圆形，开在右、关在左
        kcx = (width - r) if on else r
        kcy = r
        for y in range(height):
            dy = y + 0.5 - kcy
            if abs(dy) > knob_r:
                continue
            dx = (knob_r * knob_r - dy * dy) ** 0.5
            x0 = int(round(kcx - dx))
            x1 = int(round(kcx + dx))
            if x1 > x0:
                img.put(knob, to=(x0, y, x1, y + 1))
        return img

    for on in (False, True):
        for enabled in (True, False):
            images[(on, enabled)] = make(on, enabled)
    return images


_switch_cache: dict = {}
_switch_seq = 0
_switch_style = "Switch.TCheckbutton"


def switch_style() -> str:
    """当前主题下的拨动开关样式名（随 apply_theme 更新）。"""
    return _switch_style


# ---------------------------------------------------------------- 主题应用
def apply_theme(root: tk.Misc, dark: bool = False) -> None:
    """把 Fluent 风格应用到整个窗口；重复调用可切换深浅色。"""
    global _current
    _current = DARK if dark else LIGHT
    c = _current
    _apply_fonts(root)  # 字号随缩放变化，必须在配置样式之前完成
    style = ttk.Style(root)
    style.theme_use("clam")  # clam 是唯一允许深度自定义颜色的内置主题

    root.configure(background=c["bg"])

    # --- 容器 ---
    # 只保留实际用到的：界面里的卡片/标签/分隔线全部是 tk 原生控件
    # （由 make_card 与 tk.Label 直接设 background/foreground），
    # 因此不需要 Card.* / Switch.* / Status.* 这一批 ttk 样式。
    style.configure(".", background=c["bg"], foreground=c["fg"], font=FONT_UI)
    style.configure("TFrame", background=c["bg"])
    style.configure("TLabel", background=c["bg"], foreground=c["fg"])

    # --- 输入框 ---
    style.configure("TEntry", fieldbackground=c["surface2"], foreground=c["fg"],
                    bordercolor=c["border_strong"], lightcolor=c["border_strong"],
                    darkcolor=c["border_strong"], insertcolor=c["fg"],
                    # 纵向 _pad(6)：与按钮的 _pad(7) 配平后两者渲染等高
                    # （clam 的按钮 border 元素自带内缩，实测各缩放档位一致）。
                    padding=(_pad(9), _pad(6)))
    style.map("TEntry",
              bordercolor=[("focus", c["accent"])],
              lightcolor=[("focus", c["accent"])],
              darkcolor=[("focus", c["accent"])],
              fieldbackground=[("disabled", c["bg"])],
              foreground=[("disabled", c["faint"])])

    # --- 按钮：默认 / 主操作 / 危险 / 文字 ---
    # 质感要点（v4.8 实测结论）：
    # 1) clam 的 Button.border 元素只在 relief != "flat" 时绘制边框。
    #    用 "flat" 时四条边一个像素都不画，按钮就成了一张纯色纸片——
    #    这是「按钮扁平没质感」的真正根因。改用 "solid" 后四边都按
    #    bordercolor 画 1px 实线（已用像素采样逐边验证）。
    # 2) 底色必须与卡片 surface 不同，否则「白底白卡」同样看不出层次。
    vpad = _pad(7)
    style.configure("TButton", background=c["button_bg"], foreground=c["fg"],
                    bordercolor=c["button_border"], lightcolor=c["button_bg"],
                    darkcolor=c["button_bg"], padding=(_pad(11), vpad),
                    relief="solid", borderwidth=1, font=FONT_UI,
                    focusthickness=1, focuscolor=c["accent"])
    style.map("TButton",
              background=[("disabled", c["surface2"]),
                          ("pressed", c["button_bg_press"]),
                          ("active", c["button_bg_hover"])],
              foreground=[("disabled", c["faint"]), ("active", c["fg"]),
                          ("pressed", c["fg"])],
              bordercolor=[("disabled", c["border"]),
                           ("active", c["border_strong"]),
                           ("pressed", c["accent"])],
              lightcolor=[("active", c["button_bg_hover"]),
                          ("pressed", c["button_bg_press"])],
              darkcolor=[("active", c["button_bg_hover"]),
                         ("pressed", c["button_bg_press"])])
    # 主按钮用粗体，粗体的 linespace 比常规体多 1px（实测 24 vs 23），
    # 于是同样的 padding 会让它天然高 1px，并把整行（grid sticky="ns"）
    # 一起撑高。纵向少给 1px，让它和普通按钮、输入框同为 41px。
    style.configure("Primary.TButton", background=c["accent"],
                    foreground=c["on_accent"], bordercolor=c["accent_hover"],
                    lightcolor=c["accent"], darkcolor=c["accent_hover"],
                    padding=(_pad(14), max(2, vpad - 1)), font=FONT_UI_BOLD,
                    relief="solid", borderwidth=1)
    style.map("Primary.TButton",
              background=[("disabled", c["border_strong"]),
                          ("pressed", c["accent_press"]),
                          ("active", c["accent_hover"])],
              foreground=[("disabled", c["surface2"]), ("active", c["on_accent"]),
                          ("pressed", c["on_accent"])],
              bordercolor=[("disabled", c["border_strong"]),
                           ("pressed", c["accent_press"])],
              lightcolor=[("active", c["accent_hover"]),
                          ("pressed", c["accent_press"])],
              darkcolor=[("active", c["accent_hover"]),
                         ("pressed", c["accent_press"])])
    style.configure("Danger.TButton", background=c["button_bg"],
                    foreground=c["danger"], bordercolor=c["button_border"],
                    lightcolor=c["button_bg"], darkcolor=c["button_bg"],
                    padding=(_pad(11), vpad), font=FONT_UI,
                    relief="solid", borderwidth=1)
    style.map("Danger.TButton",
              background=[("disabled", c["surface2"]),
                          ("pressed", c["danger_soft"]),
                          ("active", c["danger_soft"])],
              foreground=[("disabled", c["faint"]), ("active", c["danger"]),
                          ("pressed", c["danger"])],
              bordercolor=[("disabled", c["border"]),
                           ("active", c["danger"]),
                           ("pressed", c["danger"])],
              lightcolor=[("active", c["danger_soft"])],
              darkcolor=[("active", c["danger_soft"])])
    # Ghost 原本是「文字按钮」（无边框无底色），但实测发现：
    # 同一行里「添加/重选」有 1px 边框、「清空」没有，并排时样式明显不齐，
    # 这正是用户反馈的「UI 样式也没对齐」。主流桌面软件（Win11 / VS Code）
    # 的次要按钮与普通按钮形状一致、只降低文字权重，因此这里改为：
    # 边框、底色、悬停/按下反馈与 TButton 完全相同，仅水平内边距略窄
    # （次要操作不需要那么宽），文字用 muted 色降一档。
    style.configure("Ghost.TButton", background=c["button_bg"],
                    foreground=c["muted"], bordercolor=c["button_border"],
                    lightcolor=c["button_bg"], darkcolor=c["button_bg"],
                    padding=(_pad(9), vpad), font=FONT_UI,
                    relief="solid", borderwidth=1)
    style.map("Ghost.TButton",
              background=[("disabled", c["surface2"]),
                          ("pressed", c["button_bg_press"]),
                          ("active", c["button_bg_hover"])],
              foreground=[("disabled", c["faint"]), ("active", c["fg"]),
                          ("pressed", c["fg"])],
              bordercolor=[("disabled", c["border"]),
                           ("active", c["border_strong"]),
                           ("pressed", c["accent"])],
              lightcolor=[("active", c["button_bg_hover"]),
                          ("pressed", c["button_bg_press"])],
              darkcolor=[("active", c["button_bg_hover"]),
                         ("pressed", c["button_bg_press"])])

    # 顶栏上的「深色/浅色」按钮：底色必须是窗口背景 bg（不是卡片 surface），
    # 否则在顶栏上会露出一块颜色不同的方块。
    style.configure("Topbar.TButton", background=c["bg"],
                    foreground=c["muted"], bordercolor=c["border_strong"],
                    lightcolor=c["bg"], darkcolor=c["bg"],
                    padding=(_pad(9), vpad), font=FONT_UI,
                    relief="solid", borderwidth=1)
    style.map("Topbar.TButton",
              background=[("pressed", c["button_bg_press"]),
                          ("active", c["button_bg_hover"])],
              foreground=[("active", c["fg"]), ("pressed", c["fg"])],
              bordercolor=[("active", c["border_strong"]),
                           ("pressed", c["accent"])],
              lightcolor=[("active", c["button_bg_hover"]),
                          ("pressed", c["button_bg_press"])],
              darkcolor=[("active", c["button_bg_hover"]),
                         ("pressed", c["button_bg_press"])])

    # 按钮布局：去掉 clam 默认的 Button.focus 额外一层。
    # 该层只是焦点环，却自带上下内边距，使按钮比同 padding 的输入框
    # 高 8px —— 这正是「输入框和按钮对不齐」的根因。
    # 焦点提示改由 bordercolor 的 focus 状态承担，视觉更干净也更对齐。
    _btn_layout = [
        ("Button.border", {"sticky": "nswe", "border": "1", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [
                ("Button.label", {"sticky": "nswe"}),
            ]}),
        ]}),
    ]
    style.layout("TButton", _btn_layout)
    style.layout("Primary.TButton", _btn_layout)
    style.layout("Danger.TButton", _btn_layout)
    style.layout("Ghost.TButton", _btn_layout)
    style.layout("Topbar.TButton", _btn_layout)

    # --- 勾选框 / 拨动开关 ---
    style.configure("TCheckbutton", background=c["surface"], foreground=c["fg"],
                    font=FONT_UI, focuscolor=c["accent"])
    style.map("TCheckbutton",
              background=[("active", c["surface"])],
              foreground=[("disabled", c["faint"])])
    style.configure("TFrame.TCheckbutton", background=c["bg"])
    style.configure("Switch.TCheckbutton", background=c["surface"],
                    foreground=c["fg"], font=FONT_UI, indicatorcolor=c["surface"],
                    indicatormargin=(0, 0, 8, 0))
    style.map("Switch.TCheckbutton",
              background=[("active", c["surface"])],
              foreground=[("disabled", c["faint"])])

    # --- Notebook（标签页） ---
    style.configure("TNotebook", background=c["bg"], borderwidth=0, tabmargins=0)
    style.configure("TNotebook.Tab", background=c["bg"], foreground=c["muted"],
                    padding=(_pad(12), _pad(8)), font=FONT_UI, borderwidth=0)
    style.map("TNotebook.Tab",
              background=[("selected", c["bg"])],
              foreground=[("selected", c["accent"]), ("active", c["fg"])],
              expand=[("selected", (0, 0, 0, 0))])

    # --- 进度条 ---
    style.configure("TProgressbar", background=c["accent"],
                    troughcolor=c["border"], bordercolor=c["border"],
                    lightcolor=c["accent"], darkcolor=c["accent"], thickness=max(4, int(round(6 * _current_scale))))

    # --- Treeview（结果表） ---
    style.configure("Treeview", background=c["surface"], fieldbackground=c["surface"],
                    foreground=c["fg"], bordercolor=c["border"], rowheight=max(28, int(round(30 * _current_scale))),
                    font=FONT_UI, borderwidth=0)
    style.configure("Treeview.Heading", background=c["surface2"],
                    foreground=c["muted"], font=FONT_SMALL, relief="flat",
                    padding=(_pad(8), _pad(7)), borderwidth=0)
    style.map("Treeview.Heading", background=[("active", c["surface2"])])
    style.map("Treeview", background=[("selected", c["accent_soft"])],
              foreground=[("selected", c["fg"])])

    # --- 滚动条 / 下拉 ---
    style.configure("TScrollbar", background=c["border_strong"],
                    troughcolor=c["surface2"], bordercolor=c["surface2"],
                    arrowcolor=c["muted"], borderwidth=0, arrowsize=12)
    style.map("TScrollbar", background=[("active", c["faint"])])
    style.configure("TCombobox", fieldbackground=c["surface2"], background=c["surface"],
                    foreground=c["fg"], bordercolor=c["border_strong"],
                    lightcolor=c["border_strong"], darkcolor=c["border_strong"],
                    arrowcolor=c["muted"],
                    # Combobox 走 Combobox.field 元素，同样的 padding 下比
                    # Entry / 按钮矮 2px（实测 43 vs 45），这里多给 1px 配平，
                    # 保证「筛选」下拉与右侧「打开位置/重试失败项」等高。
                    padding=(_pad(8), _pad(7)))
    style.map("TCombobox",
              fieldbackground=[("readonly", c["surface2"])],
              bordercolor=[("focus", c["accent"])],
              lightcolor=[("focus", c["accent"])],
              darkcolor=[("focus", c["accent"])])

    # 开关图片按当前配色重建（切换主题时颜色必须跟着变）。
    # ttk 的 element 一旦创建就无法删除，所以每次应用主题都用新的
    # 元素名与样式名（_switch_seq 递增），避免 "Duplicate element"。
    global _switch_seq, _switch_style
    _switch_seq += 1
    elem = f"Switch{_switch_seq}.indicator"
    style_name = f"Switch{_switch_seq}.TCheckbutton"
    _switch_cache.clear()
    imgs = _switch_images(root, height=int(round(22 * _current_scale)),
                          pad=max(2, int(round(3 * _current_scale))))
    _switch_cache.update(imgs)
    # 图片必须挂到 root 上保活：ttk 元素只保存图片名，Python 侧若没有
    # 强引用，PhotoImage 被 GC 后 Tcl 端就只剩一个失效的 "pyimageN"。
    keep = getattr(root, "_theme_images", None)
    if keep is None:
        keep = []
        try:
            root._theme_images = keep
        except (AttributeError, tk.TclError):
            pass
    keep.extend(imgs.values())
    style.element_create(elem, "image", imgs[(False, True)],
                         ("disabled", imgs[(False, False)]),
                         ("selected", imgs[(True, True)]),
                         ("selected", "disabled", imgs[(True, False)]),
                         border=0, sticky="")
    style.configure(style_name, background=c["surface"], foreground=c["fg"],
                    font=FONT_UI, indicatorcolor=c["surface"],
                    indicatormargin=(0, 0, 8, 0))
    style.map(style_name,
              background=[("active", c["surface"])],
              foreground=[("disabled", c["faint"])])
    style.layout(style_name, [
        ("Checkbutton.padding", {"sticky": "nswe", "children": [
            ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
                (elem, {"side": "left", "sticky": ""}),
                ("Checkbutton.label", {"side": "left", "sticky": "nswe"}),
            ]}),
        ]}),
    ])
    _switch_style = style_name
    style.layout("Switch.TCheckbutton", [
        ("Checkbutton.padding", {"sticky": "nswe", "children": [
            ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
                ("Switch.indicator", {"side": "left", "sticky": ""}),
                ("Checkbutton.label", {"side": "left", "sticky": "nswe"}),
            ]}),
        ]}),
    ])


def _pad(base: int) -> int:
    """内边距随缩放同步放大，否则字号变大后控件会挤在一起、留白比例失衡。"""
    return max(2, int(round(base * _current_scale)))


def make_card(parent: tk.Misc, title: str, hint: str = "",
              icon: str = "") -> tuple[tk.Frame, tk.Frame]:
    """生成一张卡片：返回 (卡片外框, 内容区)。

    用 tk.Frame + highlightthickness 画真实 1px 描边——ttk 的 Frame 在 clam
    主题下无法可靠地渲染边框色，原生 Frame 的 highlight 环才是稳定的做法。
    """
    c = _current
    card = tk.Frame(parent, background=c["surface"],
                    highlightbackground=c["border"], highlightcolor=c["border"],
                    highlightthickness=1, borderwidth=0)
    inner = tk.Frame(card, background=c["surface"])
    inner.pack(fill="both", expand=True, padx=_pad(14), pady=_pad(10))
    head = tk.Frame(inner, background=c["surface"])
    head.pack(fill="x", pady=(0, _pad(8)))
    if icon:
        tk.Label(head, text=icon, background=c["surface"],
                 foreground=c["faint"], font=FONT_SMALL).pack(side="left",
                                                              padx=(0, 6))
    tk.Label(head, text=title, background=c["surface"], foreground=c["fg"],
             font=FONT_TITLE).pack(side="left")
    if hint:
        tk.Label(head, text=hint, background=c["surface"],
                 foreground=c["faint"], font=FONT_SMALL).pack(side="right")
    body = tk.Frame(inner, background=c["surface"])
    body.pack(fill="both", expand=True)
    return card, body


def style_text(widget: tk.Text) -> None:
    """把 tk.Text 的配色同步到当前主题（Text 不受 ttk.Style 管辖）。"""
    c = _current
    widget.configure(background=c["surface2"], foreground=c["fg"],
                     insertbackground=c["fg"], selectbackground=c["accent_soft"],
                     selectforeground=c["fg"])
