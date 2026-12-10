# -*- coding: utf-8 -*-
"""GUI 与配置回归测试；不启动主事件循环，不触碰真实配置。"""
from __future__ import annotations

import importlib.util
import json
import queue
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[2]  # 本文件在 开发\测试\ 下，上两级是项目根
sys.path.insert(0, str(PROJECT_ROOT))

import engine

SPEC = importlib.util.spec_from_file_location(
    "unpack_gui", PROJECT_ROOT / "解压助手.pyw")
gui = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gui)


def _destroy_app(app) -> None:
    """统一销毁真实 Tk App：先取消所有 after 定时器，再 destroy。

    真实 App 在 __init__ 里就挂了 after(_poll) 与 after(_auto_zoom)。
    直接 destroy() 会让已排队的回调在下一轮事件循环找不到宿主命令，
    打出「invalid command name \"..._poll\"」这类 Tcl 错误。测试收尾必须
    走这里，异常路径用 try/finally 保证两步都执行。
    """
    try:
        app._shutdown_callbacks()
    finally:
        app.destroy()


class GuiTests(unittest.TestCase):
    def test_worker_uses_plain_snapshots_and_reports_failure(self):
        app = gui.App.__new__(gui.App)
        app.q = queue.Queue()
        app.stop_event = threading.Event()
        with mock.patch.object(engine, "run_scan", side_effect=RuntimeError("boom")) as run:
            app._work([r"D:\plain-folder"], "plain-password", True)
        run.assert_called_once()
        args = run.call_args.args
        self.assertEqual([Path(r"D:\plain-folder")], args[0])
        self.assertEqual(("plain-password", True), (args[1], args[2]))
        events = []
        while not app.q.empty():
            events.append(app.q.get())
        self.assertEqual("failed", events[-1][1][1]["outcome"])

    def test_atomic_config_and_disabled_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            with mock.patch.object(gui, "CONFIG_FILE", config):
                gui.save_config({"password": "secret", "folder_small": "测试"})
                self.assertEqual("secret", gui.load_config()["password"])
                self.assertFalse(config.with_suffix(".tmp").exists())

    def test_save_config_failure_is_visible_but_not_modal(self):
        """保存失败要看得见，但绝不能弹模态框——关窗场景下弹窗会挡住关闭动作。"""
        app = gui.App.__new__(gui.App)
        app.cfg = dict(gui.DEFAULTS)
        values = {"pwd": "x", "roots": "a;b", "out": "c",
                  "remember": False, "delete": False, "boxes": True,
                  "extra": False, "rename": False, "sz": ""}
        for attr, key in (("var_pwd", "pwd"), ("var_roots", "roots"),
                          ("var_out", "out"), ("var_boxes", "boxes"),
                          ("var_remember", "remember"), ("var_delete", "delete"),
                          ("var_extra", "extra"), ("var_rename", "rename"),
                          ("var_7z", "sz")):
            variable = mock.Mock()
            variable.get.return_value = values[key]
            setattr(app, attr, variable)
        app._append_line = mock.Mock()
        app._zoom_offset = 0.0
        with mock.patch.object(gui, "save_config", side_effect=OSError("denied")), \
                mock.patch.object(gui.messagebox, "showerror") as error:
            self.assertFalse(app._save_config(notify=True))
            error.assert_not_called()  # 不再弹模态框
        logged = " ".join(str(c.args[0]) for c in app._append_line.call_args_list
                          if c.args)
        self.assertIn("配置保存失败", logged)
        self.assertEqual("", app.cfg["password"])
        self.assertTrue(app.cfg["clean_empty_boxes"])

    def test_save_config_recreates_vanished_data_dir(self):
        """运行目录被删掉后（exe 版 %TEMP% 清理工具/用户手动删），保存必须自动重建目录。

        对应真实报错「[Errno 2] No such file or directory: ...\\config.tmp」。
        """
        with tempfile.TemporaryDirectory() as tmp:
            narrowed = Path(tmp) / "批量解压助手"  # 尚不存在，模拟目录已消失
            cfg = narrowed / "config.json"
            with mock.patch.object(gui, "CONFIG_FILE", cfg):
                gui.save_config({"password": "", "folder_roots": ""})
                self.assertTrue(cfg.is_file(), "父目录应被自动重建并写入配置")
                self.assertEqual("", gui.load_config()["folder_roots"])
                self.assertFalse(cfg.with_suffix(".tmp").exists())

    def test_corrupt_config_keeps_last_three_snapshots(self):
        """配置损坏同样保留最近 3 份现场：连续损坏不会互相顶掉（与 state.json 一致）。"""
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            backup = config.with_suffix(".bak")
            with mock.patch.object(gui, "CONFIG_FILE", config):
                for i in range(1, 4):
                    config.write_text(f"{{ 第{i}次损坏", encoding="utf-8")
                    cfg = gui.load_config()
                    self.assertIn("password", cfg, "损坏时应回退默认值")
                self.assertEqual(["{ 第3次损坏", "{ 第2次损坏", "{ 第1次损坏"],
                                 [p.read_text(encoding="utf-8")
                                  for p in (backup, Path(f"{backup}.1"),
                                            Path(f"{backup}.2"))])
                self.assertTrue(config.is_file(), "config.json 只复制不挪走")
                self.assertFalse(Path(f"{backup}.tmp").exists())

    def test_legacy_two_folder_config_is_merged(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            config.write_text(json.dumps({
                "password": "p", "folder_small": "D:/下载目录B",
                "folder_split": "D:/下载目录A", "remember_password": True,
                "delete_original": False}, ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(gui, "CONFIG_FILE", config):
                app = gui.App()
                try:
                    self.assertEqual(["D:/下载目录B", "D:/下载目录A"],
                                     gui.engine.split_paths(app.var_roots.get()))
                finally:
                    _destroy_app(app)

    def test_add_root_appends_without_overwriting(self):
        app = gui.App.__new__(gui.App)
        app.var_roots = type("V", (), {
            "get": lambda self: "D:/下载目录B",
            "set": lambda self, v: setattr(self, "value", v),
        })()
        with mock.patch.object(gui.filedialog, "askdirectory", return_value="D:/下载目录A"):
            app._add_root()
        self.assertEqual(["D:/下载目录B", "D:/下载目录A"],
                         gui.engine.split_paths(app.var_roots.value))

    def test_add_root_skips_duplicate(self):
        app = gui.App.__new__(gui.App)
        app.var_roots = type("V", (), {
            "get": lambda self: "D:/下载目录B",
            "set": lambda self, v: setattr(self, "value", v),
        })()
        with mock.patch.object(gui.filedialog, "askdirectory", return_value="D:/下载目录B"):
            app._add_root()
        self.assertFalse(hasattr(app.var_roots, "value"),
                         "重复文件夹不应被追加")

    def test_replace_root_overwrites_selection(self):
        """选错了要能重选：替换掉全部旧内容，而不是又追加一条。"""
        app = gui.App.__new__(gui.App)
        app.var_roots = type("V", (), {
            "get": lambda self: "D:/下载目录B;D:/下载目录A",
            "set": lambda self, v: setattr(self, "value", v),
        })()
        with mock.patch.object(gui.filedialog, "askdirectory", return_value="E:/正确的下载"):
            app._replace_root()
        self.assertEqual(["E:/正确的下载"],
                         gui.engine.split_paths(app.var_roots.value))

    def test_replace_root_cancel_keeps_old_value(self):
        app = gui.App.__new__(gui.App)
        app.var_roots = type("V", (), {
            "get": lambda self: "D:/下载目录B",
            "set": lambda self, v: setattr(self, "value", v),
        })()
        with mock.patch.object(gui.filedialog, "askdirectory", return_value=""):
            app._replace_root()
        self.assertFalse(hasattr(app.var_roots, "value"), "取消选择不应清空原值")

    def test_clear_roots_empties_field(self):
        app = gui.App.__new__(gui.App)
        app.var_roots = type("V", (), {
            "get": lambda self: "D:/下载目录B",
            "set": lambda self, v: setattr(self, "value", v),
        })()
        app._clear_roots()
        self.assertEqual("", app.var_roots.value)

    def test_clear_password_empties_field(self):
        app = gui.App.__new__(gui.App)
        app.var_pwd = type("V", (), {
            "get": lambda self: "secret",
            "set": lambda self, v: setattr(self, "value", v),
        })()
        app.ent_pwd = mock.Mock()
        app._clear_password()
        self.assertEqual("", app.var_pwd.value)
        app.ent_pwd.focus_set.assert_called_once()

    def test_layout_fields_are_left_aligned(self):
        """主区三个输入框（密码/文件夹/输出）必须同左边界同宽度；
        高级选项展开后 7z 路径行也保持对齐。"""
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(gui, "CONFIG_FILE", Path(tmp) / "config.json"):
                app = gui.App()
                try:
                    app.geometry("1000x900")
                    app.update()
                    entries = [w for w in self._walk(app)
                               if w.winfo_class() == "TEntry"
                               and w.winfo_ismapped()]
                    self.assertEqual(3, len(entries), "主区应有三个可见输入框")
                    lefts = {w.winfo_rootx() for w in entries}
                    widths = {w.winfo_width() for w in entries}
                    self.assertEqual(1, len(lefts), f"输入框左边界不一致: {lefts}")
                    self.assertEqual(1, len(widths), f"输入框宽度不一致: {widths}")
                    # 展开高级选项：7z 路径行同样可见且不溢出
                    app._toggle_advanced()  # 折叠按钮现在是切换式，调一次即展开
                    app.update()
                    self.assertTrue(app.var_adv_open.get(), "第一次调用应展开")
                    advanced_entries = [w for w in self._walk(app)
                                        if w.winfo_class() == "TEntry"
                                        and w.winfo_ismapped()]
                    self.assertEqual(4, len(advanced_entries),
                                     "展开后应看到 7z 路径输入框")
                finally:
                    _destroy_app(app)

    def test_layout_has_no_overflow_at_common_widths(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(gui, "CONFIG_FILE", Path(tmp) / "config.json"):
                app = gui.App()
                try:
                    for geo in ("760x520", "900x640", "1200x760"):
                        app.geometry(geo)
                        app.update()
                        W = app.winfo_width()
                        rights = [w.winfo_rootx() - app.winfo_rootx() + w.winfo_width()
                                  for w in self._walk(app)
                                  if w.winfo_class() in
                                  ("TButton", "TEntry", "TCheckbutton", "TLabel")]
                        self.assertLessEqual(max(rights), W, f"{geo} 有控件溢出窗口")
                finally:
                    _destroy_app(app)

    @staticmethod
    def _walk(widget):
        for child in widget.winfo_children():
            yield child
            yield from GuiTests._walk(child)

    def test_run_controls_include_nested_buttons(self):
        """按钮放进子 Frame 后，运行中仍必须被禁用。"""
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(gui, "CONFIG_FILE", Path(tmp) / "config.json"):
                app = gui.App()
                try:
                    texts = [c.cget("text") for c in app.run_controls
                             if isinstance(c, gui.ttk.Button)]
                    for expected in ("清空", "添加", "重选", "浏览"):
                        self.assertIn(expected, texts)
                finally:
                    _destroy_app(app)

    def test_missing_engine_progress_is_failed(self):
        app = gui.App.__new__(gui.App)
        app.q = queue.Queue()
        app.worker = mock.Mock()
        app.worker.is_alive.return_value = False
        app.close_pending = False
        app.btn_start = {"state": "normal"}
        app.btn_stop = mock.Mock()
        app.var_progress = mock.Mock()
        app.var_status = mock.Mock()
        app._append_line = mock.Mock()
        app._set_controls_enabled = mock.Mock()
        app._update_result_buttons = mock.Mock()  # 无真实控件，收尾刷新单独测
        app.after = mock.Mock()
        app.q.put(("done", ("启动失败", {"outcome": "failed"})))
        app._poll()
        app.var_progress.set.assert_called_with("异常结束")

    def test_instruction_text_wraps_and_fits_narrow_window(self):
        """v4.3：原「说明文字」整块已由卡片内提示替代，改为校验布局不溢出。"""
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(gui, "CONFIG_FILE", Path(tmp) / "config.json"):
                app = gui.App()
                try:
                    for width in (660, 1200, 660):
                        app.geometry(f"{width}x600")
                        app.update()
                        W = app.winfo_width()
                        rights = [w.winfo_rootx() - app.winfo_rootx() + w.winfo_width()
                                  for w in self._walk(app)
                                  if w.winfo_class() in
                                  ("TButton", "TEntry", "TCheckbutton", "TLabel",
                                   "TCombobox", "Treeview")]
                        self.assertLessEqual(max(rights), W,
                                             f"{width} 有控件溢出窗口")
                finally:
                    _destroy_app(app)

    def test_close_waits_for_worker(self):
        app = gui.App.__new__(gui.App)
        app.worker = mock.Mock()
        app.worker.is_alive.return_value = True
        app.close_pending = False
        app.var_progress = mock.Mock()
        app._save_config = mock.Mock()
        app._stop = mock.Mock()
        app.destroy = mock.Mock()
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True):
            app._on_close()
        self.assertTrue(app.close_pending)
        app._stop.assert_called_once()
        app.destroy.assert_not_called()
        app.worker.is_alive.return_value = False
        app.q = queue.Queue()
        app.after = mock.Mock()
        app._poll()
        app.destroy.assert_called_once()

    def test_password_with_quote_is_rejected(self):
        app = gui.App.__new__(gui.App)
        app.worker = None
        app.var_pwd = type("V", (), {"get": lambda self: 'has"quote'})()
        with mock.patch.object(gui.messagebox, "showwarning") as warn:
            app._start()
        warn.assert_called_once()
        self.assertIn("双引号", warn.call_args.args[1])

    def test_mode_banner_follows_delete_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(gui, "CONFIG_FILE", Path(tmp) / "config.json"):
                gui.save_config({"password": "x", "folder_small": "", "folder_split": "",
                                 "remember_password": False, "delete_original": False})
                app = gui.App()
                try:
                    app.update()
                    self.assertIn("演练模式", app.txt.get("1.0", "end"))
                    app.var_delete.set(True)
                    app._mode_changed()
                    self.assertIn("正式模式", app.txt.get("1.0", "end"))
                    app.var_delete.set(False)
                    app._mode_changed()
                    self.assertIn("演练模式", app.txt.get("1.0", "end").strip().splitlines()[-1])
                finally:
                    _destroy_app(app)

    def test_progress_event_updates_status(self):
        app = gui.App.__new__(gui.App)
        app.q = queue.Queue()
        app.worker = mock.Mock()
        app.worker.is_alive.return_value = True
        app.__dict__["close_pending"] = False
        app.done_count = 1
        app.total_count = 4
        app.__dict__["current_job_id"] = "job-id-A"
        app.__dict__["current_name"] = "任务A"
        app.var_progress = mock.Mock()
        app._append_line = mock.Mock()
        app.after = mock.Mock()
        # P2-1：进度按稳定身份（job_id）比对，显示文本里带序号也不影响。
        app.q.put(("start", ("job-id-A", "[1/4] 任务A")))
        app.q.put(("pct", ("job-id-A", 42)))
        app._poll()
        app.var_progress.set.assert_any_call("进度 1/4 · 当前 42%")

    def test_deep_output_dir_is_accepted(self):
        """父级都不存在的深层输出目录不该被 GUI 拦住（引擎会 mkdir(parents=True)）。

        注意：_start() 内部会调用 _save_config() 写配置文件，因此这里必须同时
        mock CONFIG_FILE 与 save_config，绝不能让它碰到真实的 config.json。
        """
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "来源"
            src.mkdir()
            deep_out = base / "资料" / "新建" / "输出"   # 父级也不存在
            captured = {}

            def fake_run_scan(inputs, password, delete, stop, reporter, **kw):
                captured["inputs"] = [str(p) for p in inputs]
                captured["output_dir"] = kw.get("output_dir")
                return {"ok": 0, "skip": 0, "partial": 0,
                        "stopped": False, "outcome": "finished"}

            with mock.patch.object(gui, "CONFIG_FILE", base / "config.json"), \
                    mock.patch.object(gui, "save_config") as save, \
                    mock.patch.object(gui.messagebox, "showwarning") as warn, \
                    mock.patch.object(gui.engine, "find_7z", return_value="fake-7z"), \
                    mock.patch.object(gui.engine, "run_scan", side_effect=fake_run_scan):
                app = gui.App()
                try:
                    app.var_pwd.set("pw")
                    app.var_roots.set(str(src))
                    app.var_out.set(str(deep_out))
                    app.var_delete.set(False)
                    app._start()
                    app.worker.join(timeout=5)
                finally:
                    _destroy_app(app)

            warn.assert_not_called()
            save.assert_called_once()
            self.assertEqual([str(src)], captured["inputs"])
            self.assertEqual(deep_out, captured["output_dir"])

    def test_output_dir_that_is_a_file_is_still_rejected(self):
        """保留的检查：输出位置已存在但不是文件夹时仍要拦。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "来源"
            src.mkdir()
            not_a_dir = base / "其实是个文件"
            not_a_dir.write_text("x", encoding="utf-8")
            with mock.patch.object(gui, "CONFIG_FILE", base / "config.json"), \
                    mock.patch.object(gui, "save_config"), \
                    mock.patch.object(gui.messagebox, "showwarning") as warn:
                app = gui.App()
                try:
                    app.var_pwd.set("pw")
                    app.var_roots.set(str(src))
                    app.var_out.set(str(not_a_dir))
                    app._start()
                finally:
                    _destroy_app(app)
            warn.assert_called_once()
            self.assertIn("不是文件夹", warn.call_args.args[1])




class ResultPanelTests(unittest.TestCase):
    """v4.1 #1：本轮结果标签页、筛选、重试失败项。"""

    def _app(self, tmp):
        with mock.patch.object(gui, "CONFIG_FILE", Path(tmp) / "config.json"):
            return gui.App()

    @staticmethod
    def _end_event(app, name, status, retriable, archive=""):
        app.q.put(("end", (name, status, f"{name} 的详情",
                           {"retriable": retriable, "archive": archive,
                            "target": ""})))
        app._poll()

    def test_notebook_has_two_tabs_and_log_widget(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            try:
                self.assertEqual(2, len(app.notebook.tabs()))
                self.assertEqual("运行日志", app.notebook.tab(0, "text"))
                self.assertEqual("本轮结果", app.notebook.tab(1, "text"))
                self.assertEqual("disabled", app.txt.cget("state"))
            finally:
                _destroy_app(app)

    def test_end_events_populate_tree_and_tab_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            try:
                app.worker = mock.Mock()
                app.worker.is_alive.return_value = True
                self._end_event(app, "任务A", "ok", False)
                self._end_event(app, "任务B", "skip", True)
                self._end_event(app, "任务C", "skip", False)
                self.assertEqual(3, len(app.results))
                self.assertEqual(3, len(app.tree.get_children()))
                self.assertEqual("本轮结果 (3)", app.notebook.tab(1, "text"))
                tags = {app.tree.item(i, "values")[0]: app.tree.item(i, "tags")[0]
                        for i in app.tree.get_children()}
                self.assertEqual({"任务A": "ok", "任务B": "bad", "任务C": "benign"},
                                 tags)
            finally:
                _destroy_app(app)

    def test_filter_shows_only_retriable(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            try:
                app.worker = mock.Mock()
                app.worker.is_alive.return_value = True
                self._end_event(app, "任务A", "ok", False)
                self._end_event(app, "任务B", "partial", True)
                self._end_event(app, "任务C", "skip", False)
                app.var_filter.set("需处理")
                app._refresh_tree()
                rows = [app.tree.item(i, "values")[0]
                        for i in app.tree.get_children()]
                self.assertEqual(["任务B"], rows)
                app.var_filter.set("全部")
                app._refresh_tree()
                self.assertEqual(3, len(app.tree.get_children()))
            finally:
                _destroy_app(app)

    def test_retry_collects_retriable_paths_and_passes_only_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "来源"
            src.mkdir()
            (src / "坏包.rar").write_bytes(b"x")
            (src / "好包.rar").write_bytes(b"x")
            captured = {}

            def fake_run_scan(inputs, password, delete, stop, reporter, **kw):
                captured["only_paths"] = kw.get("only_paths")
                return {"ok": 0, "skip": 0, "partial": 0,
                        "stopped": False, "outcome": "finished"}

            with mock.patch.object(gui, "CONFIG_FILE", base / "config.json"), \
                    mock.patch.object(gui, "save_config"), \
                    mock.patch.object(gui.engine, "find_7z", return_value="fake-7z"), \
                    mock.patch.object(gui.engine, "run_scan", side_effect=fake_run_scan):
                app = gui.App()
                try:
                    app.var_roots.set(str(src))
                    app.var_delete.set(False)
                    app.worker = mock.Mock()
                    app.worker.is_alive.return_value = False
                    self._end_event(app, "好包", "ok", False,
                                    archive=str(src / "好包.rar"))
                    self._end_event(app, "坏包", "skip", True,
                                    archive=str(src / "坏包.rar"))
                    self._end_event(app, "旧包", "skip", False,
                                    archive=str(src / "旧包.rar"))
                    with mock.patch.object(gui.messagebox, "askyesno",
                                           return_value=True) as ask:
                        app._retry_failed()
                    ask.assert_called_once()
                    self.assertIn("坏包", ask.call_args.args[1])
                    app.worker.join(timeout=5)
                finally:
                    _destroy_app(app)
            self.assertEqual([str(src / "坏包.rar")], captured["only_paths"])

    def test_retry_and_open_disabled_while_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            try:
                app.worker = mock.Mock()
                app.worker.is_alive.return_value = True
                self._end_event(app, "任务B", "skip", True, archive="x.rar")
                self.assertEqual("disabled", str(app.btn_retry["state"]))
                self.assertEqual("disabled", str(app.btn_open["state"]))
                app.worker.is_alive.return_value = False
                app._update_result_buttons()
                self.assertEqual("normal", str(app.btn_retry["state"]))
                self.assertEqual("normal", str(app.btn_open["state"]))
            finally:
                _destroy_app(app)

    def test_rebind_button_disabled_while_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            try:
                app._set_controls_enabled(False)
                self.assertEqual("disabled", str(app.btn_rebind["state"]))
                app._set_controls_enabled(True)
                self.assertEqual("normal", str(app.btn_rebind["state"]))
            finally:
                _destroy_app(app)


class RebindGuiTests(unittest.TestCase):
    """v4.1 #2：结果搬家确认链路（候选 → 确认 → 只改 target）。"""

    def _app_with_queue(self):
        app = gui.App.__new__(gui.App)
        app.q = queue.Queue()
        app.worker = mock.Mock()
        app.worker.is_alive.return_value = True
        app.close_pending = False
        app.btn_start = {"state": "disabled"}
        app.btn_stop = mock.Mock()
        app.var_progress = mock.Mock()
        app._append_line = mock.Mock()
        app._set_controls_enabled = mock.Mock()
        app._update_result_buttons = mock.Mock()
        app.after = mock.Mock()
        return app

    def test_confirm_applies_and_reports(self):
        app = self._app_with_queue()
        state = {"k": {"version": engine.STATE_VERSION, "target": "旧位置",
                       "volumes": {}, "summary": {"files": 1}}}
        cands = [{"key": "k", "name": "结果", "old_target": "旧位置",
                  "new_target": "新位置"}]
        app.q.put(("rebind_candidates", (state, cands)))
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True), \
                mock.patch.object(gui.engine, "apply_rebind",
                                  return_value=1) as apply, \
                mock.patch.object(gui.engine, "RunLogger"):
            app._poll()
        apply.assert_called_once()
        self.assertEqual(cands, apply.call_args.args[1])
        logged = " ".join(c.args[0] for c in app._append_line.call_args_list)
        self.assertIn("已重新绑定 1 条", logged)

    def test_decline_keeps_records(self):
        app = self._app_with_queue()
        app.q.put(("rebind_candidates", ({}, [{"key": "k", "name": "结果",
                                               "old_target": "a",
                                               "new_target": "b"}])))
        with mock.patch.object(gui.messagebox, "askyesno", return_value=False), \
                mock.patch.object(gui.engine, "apply_rebind") as apply:
            app._poll()
        apply.assert_not_called()
        logged = " ".join(c.args[0] for c in app._append_line.call_args_list)
        self.assertIn("已取消", logged)

    def test_no_candidates_reports_info(self):
        app = self._app_with_queue()
        app.q.put(("rebind_candidates", ({}, [])))
        with mock.patch.object(gui.messagebox, "askyesno") as ask:
            app._poll()
        ask.assert_not_called()
        logged = " ".join(c.args[0] for c in app._append_line.call_args_list)
        self.assertIn("没有找到可重新绑定", logged)

    def test_rebind_work_releases_lock_on_error(self):
        app = gui.App.__new__(gui.App)
        app.q = queue.Queue()
        app.stop_event = threading.Event()
        with mock.patch.object(gui.engine, "acquire_run_lock",
                               return_value=object()) as acquire, \
                mock.patch.object(gui.engine, "release_run_lock") as release, \
                mock.patch.object(gui.engine, "load_state",
                                  side_effect=RuntimeError("occupied")):
            app._rebind_work(r"D:\somewhere")
        acquire.assert_called_once()
        release.assert_called_once()
        events = []
        while not app.q.empty():
            events.append(app.q.get())
        self.assertEqual("failed", events[-1][1][1]["outcome"])


class V42GuiTests(unittest.TestCase):
    """v4.2：DPAPI 密码、新选项透传、日志上限、进度条、自定义 7z 路径。"""

    def test_dpapi_roundtrip(self):
        plain = "测试密码①②③"
        enc = gui.encrypt_password(plain)
        self.assertNotIn(plain, enc)
        self.assertEqual(plain, gui.decrypt_password(enc))
        self.assertEqual("", gui.encrypt_password(""))
        self.assertEqual("", gui.decrypt_password(""))

    def test_plaintext_config_migrates_to_encrypted(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            config.write_text(json.dumps({"password": "旧明文",
                                          "remember_password": True}),
                              encoding="utf-8")
            with mock.patch.object(gui, "CONFIG_FILE", config):
                app = gui.App()
                try:
                    self.assertEqual("旧明文", app.var_pwd.get())
                    self.assertTrue(app._save_config())
                finally:
                    _destroy_app(app)
                saved = json.loads(config.read_text(encoding="utf-8"))
                self.assertEqual("", saved["password"], "明文必须清空")
                self.assertTrue(saved["password_enc"])
                self.assertEqual("旧明文", gui.decrypt_password(saved["password_enc"]))

    def test_encrypted_config_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            config.write_text(json.dumps({"password": "",
                                          "password_enc": gui.encrypt_password("密文密码"),
                                          "remember_password": True}),
                              encoding="utf-8")
            with mock.patch.object(gui, "CONFIG_FILE", config):
                app = gui.App()
                try:
                    self.assertEqual("密文密码", app.var_pwd.get())
                finally:
                    _destroy_app(app)

    def test_undecryptable_password_warns_and_empties(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            config.write_text(json.dumps({"password_enc": "aGVsbG8="}),
                              encoding="utf-8")  # 合法 base64 但非 DPAPI 数据
            with mock.patch.object(gui, "CONFIG_FILE", config):
                app = gui.App()
                try:
                    app.update()
                    self.assertEqual("", app.var_pwd.get())
                    self.assertIn("无法解密", app.txt.get("1.0", "end"))
                finally:
                    _destroy_app(app)

    def test_new_options_pass_through_to_run_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "来源"
            src.mkdir()
            captured = {}

            def fake_run_scan(inputs, password, delete, stop, reporter, **kw):
                captured.update(kw)
                return {"ok": 0, "skip": 0, "partial": 0,
                        "stopped": False, "outcome": "finished"}

            with mock.patch.object(gui, "CONFIG_FILE", base / "config.json"), \
                    mock.patch.object(gui, "save_config"), \
                    mock.patch.object(gui.engine, "find_7z", return_value="fake-7z"), \
                    mock.patch.object(gui.engine, "run_scan", side_effect=fake_run_scan):
                app = gui.App()
                try:
                    app.var_roots.set(str(src))
                    app.var_extra.set(True)
                    app.var_rename.set(True)
                    app.var_7z.set(r"C:\7z\7z.exe")
                    app._start()
                    app.worker.join(timeout=5)
                finally:
                    _destroy_app(app)
            self.assertTrue(captured["extra_formats"])
            self.assertTrue(captured["conflict_rename"])
            self.assertEqual(r"C:\7z\7z.exe", captured["sevenzip_path"])

    def test_invalid_custom_7z_blocks_start(self):
        app = gui.App.__new__(gui.App)
        app.worker = None
        app.var_pwd = type("V", (), {"get": lambda self: ""})()
        app.var_roots = type("V", (), {"get": lambda self: r"D:\存在"})()
        app.var_out = type("V", (), {"get": lambda self: ""})()
        app.var_7z = type("V", (), {"get": lambda self: r"Z:\无\7z.exe"})()
        with mock.patch.object(gui.Path, "is_dir", return_value=True), \
                mock.patch.object(gui.engine, "find_7z", return_value=""), \
                mock.patch.object(gui.messagebox, "showerror") as err:
            app._start()
        err.assert_called_once()
        self.assertIn("自定义 7z 路径", err.call_args.args[1])

    def test_log_widget_is_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(gui, "CONFIG_FILE", Path(tmp) / "config.json"), \
                    mock.patch.object(gui, "GUI_LOG_KEEP_LINES", 50):
                app = gui.App()
                try:
                    for i in range(120):
                        app._append_line(f"行{i}")
                    lines = int(app.txt.index("end-1c").split(".")[0])
                    self.assertLessEqual(lines, 51)
                    self.assertIn("行119", app.txt.get("1.0", "end"))
                    self.assertNotIn("行0\n", app.txt.get("1.0", "end"))
                finally:
                    _destroy_app(app)

    def test_progress_bar_tracks_total_and_done(self):
        app = gui.App.__new__(gui.App)
        app.q = queue.Queue()
        app.worker = mock.Mock()
        app.worker.is_alive.return_value = True
        app.close_pending = False
        app.done_count = 0
        app.total_count = 0
        app.current_name = ""
        app.var_progress = mock.Mock()
        app.var_status_right = mock.Mock()
        app.progress_bar = mock.Mock()
        app._append_line = mock.Mock()
        app._add_result = mock.Mock()
        app.after = mock.Mock()
        app.q.put(("total", 4))
        app.q.put(("end", ("任务", "ok", "详情", {"retriable": False})))
        app._poll()
        app.progress_bar.config.assert_any_call(maximum=4, value=0)
        app.progress_bar.config.assert_any_call(value=1)


class FontZoomTests(unittest.TestCase):
    """v4.5：字号随窗口尺寸自动放大，手动微调以偏移量保存。"""

    def _app(self, tmp):
        """注意：返回的 app 已退出 mock 上下文，绝不能在此之后再调用
        _save_config()（会写进真实 config.json，v4.4 犯过这个错）。"""
        with mock.patch.object(gui, "CONFIG_FILE", Path(tmp) / "config.json"),                 mock.patch.object(gui, "save_config"):
            return gui.App()

    def test_font_grows_with_scale(self):
        import ui_theme
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            try:
                sizes = []
                for scale in (1.0, 1.5, 2.0):
                    app._apply_scale(scale)
                    app.update()
                    sizes.append(ui_theme.FONT_UI.metrics("linespace"))
                self.assertLess(sizes[0], sizes[1], f"字号未随缩放变大: {sizes}")
                self.assertLess(sizes[1], sizes[2], f"字号未随缩放变大: {sizes}")
            finally:
                _destroy_app(app)

    def test_base_font_is_readable(self):
        """基准字号不能太小：100% 时正文行高应 >= 20px。"""
        import ui_theme
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            try:
                app._apply_scale(1.0)
                app.update()
                self.assertGreaterEqual(ui_theme.FONT_UI.metrics("linespace"), 20,
                                        "基准字号偏小，正文行高不足 20px")
            finally:
                _destroy_app(app)

    def test_bigger_window_gives_bigger_font(self):
        """窗口越大字号越大（这是用户最关心的行为）。"""
        import ui_theme
        small = ui_theme.scale_for_size(1000, 840)
        large = ui_theme.scale_for_size(1920, 1080)
        self.assertGreater(large, small, f"大窗口字号应更大: {small} vs {large}")

    def test_scale_for_size_clamped(self):
        """自动缩放必须收敛在 AUTO_SCALE 范围内：小窗不过小、大窗不过大。"""
        import ui_theme
        self.assertEqual(ui_theme.AUTO_SCALE_MIN,
                         ui_theme.scale_for_size(200, 200))
        self.assertEqual(ui_theme.AUTO_SCALE_MAX,
                         ui_theme.scale_for_size(4000, 3000))

    def test_auto_scale_range_is_narrow(self):
        """自动缩放的跨度要克制（主流桌面软件的观感），不能翻倍。"""
        import ui_theme
        self.assertLessEqual(ui_theme.AUTO_SCALE_MAX - ui_theme.AUTO_SCALE_MIN,
                             0.35, "自动缩放跨度过大，最大化时会字大到失真")
        # 1920x1080 最大化不应超过 1.2 倍
        self.assertLessEqual(ui_theme.scale_for_size(1920, 1080), 1.20)

    def test_zoom_offset_saved_to_config(self):
        """真实落盘到临时 config.json（CONFIG_FILE mock 覆盖整个调用期）。"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            with mock.patch.object(gui, "CONFIG_FILE", cfg):
                app = gui.App()
                try:
                    app._zoom_offset = 0.3
                    self.assertTrue(app._save_config())
                    saved = json.loads(cfg.read_text(encoding="utf-8"))
                    self.assertAlmostEqual(0.3, saved["zoom_offset"], places=2)
                finally:
                    _destroy_app(app)

    def test_zoom_offset_restored_on_start(self):
        import ui_theme
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps({"zoom_offset": 0.4}), encoding="utf-8")
            with mock.patch.object(gui, "CONFIG_FILE", cfg),                     mock.patch.object(gui, "save_config"):
                app = gui.App()
                try:
                    self.assertAlmostEqual(0.4, app._zoom_offset, places=2)
                finally:
                    _destroy_app(app)
            ui_theme.set_scale(1.0)


class V50ReleaseTests(unittest.TestCase):
    """v5.0：发布形态（exe）相关的界面行为。"""

    def _app(self, tmp, **cfg):
        p = Path(tmp) / "config.json"
        if cfg:
            p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(gui, "CONFIG_FILE", p), \
                mock.patch.object(gui, "save_config"):
            return gui.App()

    def test_env_report_labels_bundled_engine(self):
        """就绪提示要能区分「自带 7-Zip」，否则用户看不出内置引擎是否生效。"""
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            try:
                with mock.patch.object(gui.engine, "ensure_bundled_7z",
                                       return_value=""), \
                        mock.patch.object(gui.engine, "find_7z",
                                         return_value=str(
                                             gui.engine._bundled_dir() / "7z.exe")):
                    app.txt.delete("1.0", "end")
                    app._env_report()
                    shown = app.txt.get("1.0", "end")
                self.assertIn("自带 7-Zip", shown)
                self.assertIn("运行目录", shown)
            finally:
                _destroy_app(app)

    def test_missing_remembered_paths_are_warned_but_kept(self):
        """记住的路径不存在时只告警、不清空——移动硬盘插回来还能继续用。"""
        missing = str(Path(tempfile.gettempdir()) / "不存在的压缩包目录xyz")
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp, folder_roots=missing)
            try:
                app.txt.delete("1.0", "end")
                app._warn_missing_paths([missing], "")
                shown = app.txt.get("1.0", "end")
                self.assertIn("现在不存在", shown)
                self.assertIn(missing, shown)
                # 关键：配置里的值不被改动
                self.assertEqual(missing, app.var_roots.get())
            finally:
                _destroy_app(app)

    def test_existing_remembered_paths_are_silent(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as good:
            app = self._app(tmp, folder_roots=good,
                            # 抑制启动期自动缩放/DPI 相关 after 回调的干扰
                            )
            try:
                # 注意：App() 构造里 _env_report 会写日志，这里只比对该方法自身的增量
                app.txt.delete("1.0", "end")
                before = app.txt.get("1.0", "end")
                app._warn_missing_paths([good], "")
                after = app.txt.get("1.0", "end")
                self.assertEqual(before, after, "路径正常时不应刷任何提示")
            finally:
                _destroy_app(app)

    def test_output_dir_that_is_a_file_is_warned(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "其实是个文件"
            f.write_text("x", encoding="utf-8")
            app = self._app(tmp)
            try:
                app.txt.delete("1.0", "end")
                app._warn_missing_paths([], str(f))
                self.assertIn("现在不存在", app.txt.get("1.0", "end"))
            finally:
                _destroy_app(app)


class StopButtonStateTests(unittest.TestCase):
    """P1-2：停止按钮三态（空闲 disabled / 运行 normal / 已请求停止 disabled）。"""

    def _app(self, tmp):
        with mock.patch.object(gui, "CONFIG_FILE", Path(tmp) / "config.json"), \
                mock.patch.object(gui, "save_config"):
            return gui.App()

    def test_idle_stop_button_is_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            try:
                app.worker = None
                app._sync_run_controls()
                self.assertEqual("disabled", str(app.btn_stop["state"]))
                self.assertEqual("normal", str(app.btn_start["state"]))
            finally:
                _destroy_app(app)

    def test_running_stop_button_is_normal_and_start_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            try:
                app.worker = mock.Mock()
                app.worker.is_alive.return_value = True
                app.stop_event.clear()
                app._sync_run_controls()
                self.assertEqual("normal", str(app.btn_stop["state"]),
                                 "运行中停止按钮必须可点击")
                self.assertEqual("disabled", str(app.btn_start["state"]))
            finally:
                app.worker = None
                _destroy_app(app)

    def test_begin_run_leaves_stop_clickable(self):
        """回归：运行中用 _sync_run_controls 后停止按钮必须是 normal，不被一并禁用。"""
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            try:
                app.worker = mock.Mock()
                app.worker.is_alive.return_value = True
                app.stop_event.clear()
                app._sync_run_controls()   # _begin_run 内部就是调它
                self.assertEqual("normal", str(app.btn_stop["state"]))
                self.assertEqual("disabled", str(app.btn_start["state"]))
                for control in app.run_controls:
                    if control is app.btn_stop:
                        continue
                    self.assertEqual("disabled", str(control["state"]))
            finally:
                app.worker = None
                _destroy_app(app)

    def test_stop_sets_event_and_disables_button(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            try:
                app.worker = mock.Mock()
                app.worker.is_alive.return_value = True
                app.stop_event.clear()
                app._sync_run_controls()
                app._stop()
                self.assertTrue(app.stop_event.is_set(), "点击停止必须置位 stop_event")
                self.assertEqual("disabled", str(app.btn_stop["state"]))
            finally:
                app.worker = None
                _destroy_app(app)

    def test_empty_state_button_disabled_while_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(tmp)
            try:
                self.assertIsNotNone(app.btn_empty_start, "空状态应有开始按钮")
                app.worker = mock.Mock()
                app.worker.is_alive.return_value = True
                app._sync_run_controls()
                self.assertEqual("disabled", str(app.btn_empty_start["state"]))
                app.worker.is_alive.return_value = False
                app._sync_run_controls()
                self.assertEqual("normal", str(app.btn_empty_start["state"]))
            finally:
                app.worker = None
                _destroy_app(app)


class AfterCallbackCleanupTests(unittest.TestCase):
    """P3-2：destroy 前必须统一取消 after 定时器。"""

    def test_shutdown_cancels_poll_and_resize_rounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(gui, "CONFIG_FILE", Path(tmp) / "config.json"), \
                    mock.patch.object(gui, "save_config"):
                app = gui.App()
                try:
                    app._resize_job = app.after(500, app._auto_zoom)
                    poll_job = app._poll_job
                    self.assertIsNotNone(poll_job)
                    # 收尾前 Tcl 队列里确实有排队的 after 作业
                    before = app.tk.call("after", "info")
                    before = before.split() if isinstance(before, str) else list(before or ())
                    self.assertTrue(before, "构造期应已排入 after 作业（_poll/_auto_zoom）")
                    with mock.patch.object(app, "after_cancel",
                                           wraps=app.after_cancel) as cancel:
                        app._shutdown_callbacks()
                    cancelled = {c.args[0] for c in cancel.call_args_list}
                    self.assertIn(poll_job, cancelled, "轮询回必须被取消")
                    self.assertIn(app.__dict__.get("_resize_job") or poll_job,
                                  cancelled | {poll_job})
                    self.assertIsNone(app._poll_job)
                    # 关键断言：收尾后 Tcl 队列必须为空——
                    # 只要还有残留，它在 destroy 后触发就会变成
                    # 「invalid command name ..._poll」的 Tcl 回调错误。
                    after = app.tk.call("after", "info")
                    after = after.split() if isinstance(after, str) else list(after or ())
                    self.assertEqual([], after, "收尾后不得残留任何 after 作业")
                finally:
                    _destroy_app(app)


class ConfigTypeValidationTests(unittest.TestCase):
    """P2-4：坏字段回退默认值且启动不崩，损坏配置留备份并告警。"""

    def _app_with(self, tmp, payload):
        cfg = Path(tmp) / "config.json"
        cfg.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(gui, "CONFIG_FILE", cfg), \
                mock.patch.object(gui, "save_config"):
            return gui.App(), cfg

    def test_bad_zoom_offset_does_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = self._app_with(tmp, {"zoom_offset": "abc"})
            try:
                self.assertEqual(0.0, app._zoom_offset)
            finally:
                _destroy_app(app)

    def test_list_folder_roots_does_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = self._app_with(tmp, {"folder_roots": ["a", "b"]})
            try:
                self.assertEqual("", app.var_roots.get())
            finally:
                _destroy_app(app)

    def test_non_string_folder_out_does_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = self._app_with(tmp, {"folder_out": 123})
            try:
                self.assertEqual("", app.var_out.get())
            finally:
                _destroy_app(app)

    def test_string_boolean_is_not_truthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = self._app_with(tmp, {"delete_original": "true"})
            try:
                self.assertFalse(app.var_delete.get(),
                                 "字符串 'true' 不能当成真值（否则会误开删除）")
            finally:
                _destroy_app(app)

    def test_malformed_json_is_backed_up_and_warned(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text("{ 这不是合法 JSON", encoding="utf-8")
            with mock.patch.object(gui, "CONFIG_FILE", cfg), \
                    mock.patch.object(gui, "save_config"):
                app = gui.App()
                try:
                    self.assertTrue(cfg.with_suffix(".bak").exists(),
                                    "损坏配置必须留一份 .bak")
                    self.assertIn("配置", app.txt.get("1.0", "end"))
                finally:
                    _destroy_app(app)


class PercentDisplayTests(unittest.TestCase):
    """P2-1：GUI 必须真的显示当前任务百分比。"""

    def test_percent_updates_with_job_identity(self):
        app = gui.App.__new__(gui.App)
        app.q = queue.Queue()
        app.worker = mock.Mock()
        app.worker.is_alive.return_value = True
        app.__dict__["close_pending"] = False
        app.__dict__["_poll_job"] = None
        app.done_count = 0
        app.total_count = 3
        app.__dict__["current_job_id"] = ""
        app.__dict__["current_name"] = ""
        app.var_progress = mock.Mock()
        app._append_line = mock.Mock()
        app.after = mock.Mock()
        app.q.put(("start", ("id-1", "[1/3] sample")))
        app.q.put(("pct", ("id-1", 87)))
        app._poll()
        app.var_progress.set.assert_any_call("进度 0/3 · 当前 87%")

    def test_percent_for_other_job_is_ignored(self):
        app = gui.App.__new__(gui.App)
        app.q = queue.Queue()
        app.worker = mock.Mock()
        app.worker.is_alive.return_value = True
        app.__dict__["close_pending"] = False
        app.__dict__["_poll_job"] = None
        app.done_count = 0
        app.total_count = 3
        app.__dict__["current_job_id"] = "id-1"
        app.__dict__["current_name"] = "[1/3] sample"
        app.var_progress = mock.Mock()
        app._append_line = mock.Mock()
        app.after = mock.Mock()
        app.q.put(("pct", ("id-2", 50)))
        app._poll()
        for call in app.var_progress.set.call_args_list:
            self.assertNotIn("50%", call.args[0])


class CloseWatchdogTests(unittest.TestCase):
    """worker 卡死时，确认关闭后超过宽限期必须直接关窗，不能让窗口无限期挂住。"""

    def setUp(self):
        # 永不结束的 worker：真线程，阻塞在用例里永远不会 set 的事件上（收尾才放行）。
        release = threading.Event()
        self.worker = threading.Thread(target=release.wait, daemon=True)
        self.worker.start()
        self.addCleanup(self.worker.join, 5)
        self.addCleanup(release.set)
        # 只换掉界面模块里的 time，用假时钟「快进」，不真等 60 秒。
        clock = mock.patch.object(gui, "time")
        self.clock = clock.start().monotonic
        self.addCleanup(clock.stop)
        self.clock.return_value = 1000.0

    def _app(self):
        app = gui.App.__new__(gui.App)
        app.q = queue.Queue()
        app.worker = self.worker
        app.stop_event = threading.Event()
        app.close_pending = False
        app._stop_requested_at = None
        app.var_progress = mock.Mock()
        app._save_config = mock.Mock()
        app._append_line = mock.Mock()
        app._sync_run_controls = mock.Mock()
        app._update_result_buttons = mock.Mock()
        app._shutdown_callbacks = mock.Mock()
        app.destroy = mock.Mock()
        app.after = mock.Mock()
        return app

    def _confirm_close(self, app) -> None:
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True):
            app._on_close()

    def test_hung_worker_is_abandoned_after_grace_period(self):
        app = self._app()
        self._confirm_close(app)
        self.assertTrue(app.close_pending)
        self.assertEqual(1000.0, app._stop_requested_at, "_stop() 应记下停止请求时刻")
        self.clock.return_value = 1000.0 + gui.CLOSE_FORCE_AFTER_S - 1
        app._poll()
        app.destroy.assert_not_called()       # 宽限期内照常等 worker 收尾
        app.after.assert_called_once()
        self.clock.return_value = 1000.0 + gui.CLOSE_FORCE_AFTER_S + 1
        app._poll()
        self.assertTrue(self.worker.is_alive(), "前提：worker 确实还没结束")
        app._shutdown_callbacks.assert_called_once()
        app.destroy.assert_called_once()
        self.assertTrue(app.__dict__["_closing"])
        app.after.assert_called_once()        # 关窗后不再排下一轮 _poll
        self.assertIn("不再等待", app._append_line.call_args.args[0])

    def test_real_window_closes_while_worker_still_running(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(gui, "CONFIG_FILE", Path(tmp) / "config.json"), \
                mock.patch.object(gui, "save_config"):
            app = gui.App()
            try:
                app.worker = self.worker
                self._confirm_close(app)
                self.clock.return_value = 1000.0 + gui.CLOSE_FORCE_AFTER_S + 1
                app._poll()
                self.assertTrue(self.worker.is_alive())
                with self.assertRaises(gui.tk.TclError):
                    app.winfo_exists()        # 窗口已被真正销毁
            finally:
                if not app.__dict__.get("_closing"):
                    _destroy_app(app)

    def test_plain_stop_never_force_closes(self):
        """只点了「停止」、没确认关窗：行为不变，worker 不退出就一直等。"""
        app = self._app()
        app._stop()
        app._append_line.reset_mock()
        self.clock.return_value = 1000.0 + 10 * gui.CLOSE_FORCE_AFTER_S
        app._poll()
        app.destroy.assert_not_called()
        app._shutdown_callbacks.assert_not_called()
        app.after.assert_called_once()
        # 也不能把仍在跑的 worker 当成已退出：那会提前放开「开始」等控件。
        app._update_result_buttons.assert_not_called()
        app._append_line.assert_not_called()

    def test_force_close_kills_leftover_7z(self):
        """强制关窗前结束本程序登记的 7z，否则它会成为孤儿继续写暂存目录。"""
        app = self._app()
        self._confirm_close(app)
        self.clock.return_value = 1000.0 + gui.CLOSE_FORCE_AFTER_S + 1
        with mock.patch.object(gui.engine, "kill_active_7z",
                               return_value=["4242（x -y）"]) as kill:
            app._poll()
        kill.assert_called_once()
        app.destroy.assert_called_once()
        logged = app._append_line.call_args.args[0]
        self.assertIn("4242", logged, "日志里要能看出结束了哪个进程")

    def test_force_close_survives_kill_failure(self):
        app = self._app()
        self._confirm_close(app)
        self.clock.return_value = 1000.0 + gui.CLOSE_FORCE_AFTER_S + 1
        with mock.patch.object(gui.engine, "kill_active_7z",
                               side_effect=OSError("taskkill gone")):
            app._poll()
        app.destroy.assert_called_once()

    def test_no_kill_on_normal_close(self):
        """worker 自己退出的正常关窗路径不该去动 7z。"""
        app = self._app()
        self._confirm_close(app)
        self.worker = mock.Mock()
        self.worker.is_alive.return_value = False
        app.worker = self.worker
        with mock.patch.object(gui.engine, "kill_active_7z") as kill:
            app._poll()
        kill.assert_not_called()
        app.destroy.assert_called_once()

    def test_grace_period_counts_from_first_stop_request(self):
        app = self._app()
        app._stop()                           # 先点了「停止」
        self.clock.return_value = 1000.0 + gui.CLOSE_FORCE_AFTER_S + 5
        self._confirm_close(app)              # 宽限期过后才关窗
        self.assertEqual(1000.0, app._stop_requested_at, "再次请求停止不应重新计时")
        app._poll()
        app.destroy.assert_called_once()
        # 新一轮开始会 clear stop_event，上一轮的时刻不能串过来。
        app.stop_event.clear()
        self.clock.return_value = 5000.0
        app._stop()
        self.assertEqual(5000.0, app._stop_requested_at)


if __name__ == "__main__":
    unittest.main(verbosity=2)
