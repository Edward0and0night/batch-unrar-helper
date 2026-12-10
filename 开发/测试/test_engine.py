# -*- coding: utf-8 -*-
"""核心流程回归测试；只操作临时目录，不读取真实下载数据。"""
from __future__ import annotations

import codecs
import importlib.util
import builtins
import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[2]  # 本文件在 开发\测试\ 下，上两级是项目根
sys.path.insert(0, str(PROJECT_ROOT))

import engine


class NullReporter(engine.Reporter):
    def line(self, text: str, tag: str = "info") -> None:
        pass


class EngineTestBase(unittest.TestCase):
    """公共夹具；不直接放测试方法，避免被子类重复执行。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.log_patch = mock.patch.object(engine, "LOG_DIR", self.root / "logs")
        self.log_patch.start()
        self.log = engine.RunLogger(NullReporter())
        self.state_patch = mock.patch.object(engine, "STATE_FILE", self.root / "state.json")
        self.state_patch.start()
        # 新增侧车文件同样必须 mock：run_scan 级测试绝不许碰到真实的项目根目录
        self.hashcache_patch = mock.patch.object(
            engine, "HASHCACHE_FILE", self.root / "hashcache.json")
        self.hashcache_patch.start()
        self.targets_patch = mock.patch.object(
            engine, "TARGETS_FILE", self.root / "targets.txt")
        self.targets_patch.start()
        self.state = {}

    def tearDown(self):
        self.log_patch.stop()
        self.state_patch.stop()
        self.hashcache_patch.stop()
        self.targets_patch.stop()
        self.tmp.cleanup()

    def make_job(self, split: bool = False) -> engine.Job:
        if split:
            parent = self.root / "123"
            parent.mkdir()
            first = parent / "sample.part1.rar"
            first.write_bytes(b"first")
            (parent / "sample.part2.rar").write_bytes(b"second")
            return engine.Job(first, parent, "sample", "split_new", self.root)
        first = self.root / "sample.rar"
        first.write_bytes(b"archive")
        return engine.Job(first, self.root, "sample", "single", self.root)

    @staticmethod
    def successful_7z(sevenzip, args, timeout=engine.SUBPROCESS_TIMEOUT, **kwargs):
        operation = args[0]
        if operation == "t":
            return 0, "Everything is Ok"
        if operation == "l":
            return 0, ("----------\nPath = 内容\nAttributes = D\n\n"
                       "Path = 内容\\payload.txt\nSize = 4\nAttributes = A\n")
        if operation == "x":
            output = Path(next(a[2:] for a in args if a.startswith("-o")))
            target = output / "内容"
            target.mkdir(parents=True)
            (target / "payload.txt").write_bytes(b"data")
            return 0, "Everything is Ok"
        raise AssertionError(args)

    def process(self, job, delete=False, state=None, stop=None, hashcache=None):
        return engine.process_job(
            job, "test-password", delete, stop or (lambda: False), self.log, "fake-7z",
            self.state if state is None else state, hashcache=hashcache)

    @staticmethod
    def occupied(names: set[str]):
        """模拟「某些卷正被别的程序占用、删不掉」。

        P2-7 之后删除有两条路径：Windows 句柄级删除（默认）与普通 unlink（回退）。
        占用属于 OS 层面的事实，两条路径都该失败，因此这里同时封住两处：
          · _delete_verified_handle 打开/标记阶段抛 _Win32DeleteUnavailable；
          · _native_unlink 抛 PermissionError。
        用 patch.multiple 返回一个组合上下文，调用方照旧 with ... 使用。
        """
        def blocked_handle(path, want, *, stop_check=None):
            if path.name in names:
                raise engine._Win32DeleteUnavailable("occupied")
            return real_handle(path, want, stop_check=stop_check)

        def blocked_unlink(path, *a, **kw):
            if path.name in names:
                raise PermissionError("occupied")
            return real_unlink(path, *a, **kw)

        real_handle = engine._delete_verified_handle
        real_unlink = engine._native_unlink
        return mock.patch.multiple(
            engine, _delete_verified_handle=blocked_handle,
            _native_unlink=blocked_unlink)


class EngineTests(EngineTestBase):

    def test_cached_result_skips_without_calling_7z(self):
        job = self.make_job()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.assertEqual("ok", self.process(job))
        with mock.patch.object(engine, "run_7z") as run:
            self.assertEqual("skip", self.process(job))
            run.assert_not_called()
        self.assertTrue(job.first_volume.exists())

    def test_missing_cached_result_reextracts_and_preserves_original(self):
        job = self.make_job()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z) as run:
            self.process(job)
            shutil.rmtree(self.root / "内容")
            self.assertEqual("ok", self.process(job, delete=True))
            self.assertGreaterEqual(run.call_count, 5)
        self.assertTrue((self.root / "内容" / "payload.txt").is_file())

    def test_same_size_replacement_does_not_use_cached_delete(self):
        job = self.make_job()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z) as run:
            self.process(job)
            job.first_volume.write_bytes(b"ARCHIVE")  # 与 archive 同为 7 字节
            self.assertEqual("skip", self.process(job, delete=True))  # 已有目标触发冲突保护
            self.assertGreaterEqual(run.call_count, 5)
        self.assertTrue(job.first_volume.exists())

    def test_legacy_state_never_deletes_without_reextract(self):
        job = self.make_job()
        state = {engine.normcase(job.first_volume): {
            "size": job.first_volume.stat().st_size, "target": str(self.root / "内容")}}
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z) as run:
            self.assertEqual("ok", self.process(job, delete=True, state=state))
            self.assertGreaterEqual(run.call_count, 3)
        self.assertFalse(job.first_volume.exists())

    def test_changed_later_volume_invalidates_cache(self):
        job = self.make_job(split=True)
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z) as run:
            self.process(job)
            (job.parent / "sample.part2.rar").write_bytes(b"SECOND")
            self.assertEqual("skip", self.process(job, delete=True))  # 冲突保护并保留新卷
            self.assertGreaterEqual(run.call_count, 5)
        self.assertTrue(job.first_volume.exists())
        self.assertTrue((job.parent / "sample.part2.rar").exists())

    def test_volume_added_during_extract_preserves_entire_set(self):
        job = self.make_job(split=True)

        def add_volume(sevenzip, args, timeout=engine.SUBPROCESS_TIMEOUT, **kwargs):
            if args[0] == "x":
                (job.parent / "sample.part3.rar").write_bytes(b"new")
            return self.successful_7z(sevenzip, args, timeout)

        with mock.patch.object(engine, "run_7z", side_effect=add_volume):
            self.assertEqual("partial", self.process(job, delete=True))
        self.assertTrue(all(p.exists() for p in job.parent.iterdir()))

    def test_cached_delete_with_new_volume_preserves_entire_set(self):
        job = self.make_job(split=True)
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.process(job)
        (job.parent / "sample.part3.rar").write_bytes(b"new")
        self.assertEqual("skip", self.process(job, delete=True))  # 重新解压后冲突，仍不删任何卷
        self.assertTrue(all(p.exists() for p in job.parent.iterdir()))

    def test_modified_result_reextracts_instead_of_cached_delete(self):
        job = self.make_job()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z) as run:
            self.process(job)
            (self.root / "内容" / "payload.txt").write_bytes(b"changed")
            self.assertEqual("skip", self.process(job, delete=True))
            self.assertGreaterEqual(run.call_count, 5)
        self.assertTrue(job.first_volume.exists())

    def test_volume_changed_during_extract_is_not_deleted(self):
        job = self.make_job()

        def replace_volume(sevenzip, args, timeout=engine.SUBPROCESS_TIMEOUT, **kwargs):
            if args[0] == "x":
                job.first_volume.write_bytes(b"changed during extract")
            return self.successful_7z(sevenzip, args, timeout)

        with mock.patch.object(engine, "run_7z", side_effect=replace_volume):
            self.assertEqual("partial", self.process(job, delete=True))
        self.assertTrue(job.first_volume.exists())

    def test_partial_delete_keeps_first_volume_for_retry(self):
        job = self.make_job(split=True)
        (job.parent / "sample.part3.rar").write_bytes(b"third")
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                self.occupied({"sample.part2.rar"}), \
                mock.patch.object(engine.time, "sleep"):
            self.assertEqual("partial", self.process(job, delete=True))
        self.assertTrue(job.first_volume.exists())
        self.assertTrue((job.parent / "sample.part2.rar").exists())
        self.assertTrue((job.parent / "sample.part3.rar").exists())

    def test_state_save_failure_blocks_delete(self):
        job = self.make_job()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                mock.patch.object(engine, "save_state", side_effect=OSError("disk full")):
            self.assertEqual("skip", self.process(job, delete=True))
        self.assertTrue(job.first_volume.exists())
        self.assertTrue((self.root / "内容" / "payload.txt").exists())

    def test_old_staging_result_is_not_removed(self):
        job = self.make_job()
        old = self.root / "__unpack_tmp_sample_manual"
        old.mkdir()
        (old / "keep.txt").write_text("keep", encoding="utf-8")
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.process(job)
        self.assertEqual("keep", (old / "keep.txt").read_text(encoding="utf-8"))

    def test_failed_extract_cleanup_error_is_reported(self):
        job = self.make_job()
        self.log.item_end = mock.Mock()

        def fail_extract(sevenzip, args, timeout=engine.SUBPROCESS_TIMEOUT, **kwargs):
            if args[0] == "x":
                return 1, "CRC Failed"
            return self.successful_7z(sevenzip, args, timeout)

        with mock.patch.object(engine, "run_7z", side_effect=fail_extract), \
                mock.patch.object(engine.shutil, "rmtree", side_effect=OSError("occupied")):
            self.assertEqual("skip", self.process(job))
        detail = self.log.item_end.call_args.args[2]
        self.assertIn("清理失败", detail)
        self.assertTrue(job.first_volume.exists())

    def test_volume_enumeration_error_is_not_success(self):
        job = self.make_job(split=True)
        with mock.patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
            self.assertEqual("skip", self.process(job, delete=True))
        self.assertTrue(job.first_volume.exists())

    def test_missing_7z_reports_terminal_result(self):
        reporter = mock.Mock(spec=engine.Reporter)
        with mock.patch.object(engine, "LOG_DIR", self.root / "logs"), \
                mock.patch.object(engine, "find_7z", return_value=""):
            result = engine.run_scan([self.root], "x", False, lambda: False, reporter)
        self.assertEqual("failed", result["outcome"])
        self.assertEqual("failed", reporter.done.call_args.args[1]["outcome"])


class OutputDirTests(EngineTestBase):
    """新增的「指定解压结果目录」功能。"""

    def test_output_dir_overrides_default_layout(self):
        sub = self.root / "分类"
        sub.mkdir()
        (sub / "solo.rar").write_bytes(b"archive")
        box = self.root / "71052"
        box.mkdir()
        (box / "set.part1.rar").write_bytes(b"v")
        (box / "set.part2.rar").write_bytes(b"v")
        out = self.root / "解压结果"
        jobs, _ = engine.scan_roots([self.root], set(), out)
        self.assertEqual(2, len(jobs))
        for job in jobs:
            self.assertEqual(engine.normcase(out.resolve()),
                             engine.normcase(job.result_parent.resolve()),
                             "指定输出目录后所有结果都应落在该目录")

    def test_no_output_dir_keeps_original_layout(self):
        sub = self.root / "分类"
        sub.mkdir()
        (sub / "solo.rar").write_bytes(b"archive")
        jobs, _ = engine.scan_roots([self.root], set(), None)
        job = next(j for j in jobs if j.base == "solo")
        self.assertEqual(engine.normcase(sub.resolve()), engine.normcase(job.result_parent))

    def test_extract_goes_to_output_dir_and_original_deleted(self):
        job = self.make_job()
        out = self.root / "输出"
        out.mkdir()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                mock.patch.object(engine, "save_state"):
            relocated = engine.Job(job.first_volume, job.parent, job.base, job.kind, out)
            status = engine.process_job(relocated, "pw", True, lambda: False, self.log,
                                        "fake", {})
        self.assertEqual("ok", status)
        self.assertTrue((out / "内容" / "payload.txt").is_file())
        self.assertFalse((self.root / "内容").exists(), "结果不应再落到原处")
        self.assertFalse(job.first_volume.exists())

    def test_output_dir_inside_scan_root_is_skipped(self):
        out = self.root.resolve() / "输出"
        out.mkdir()
        (out / "内嵌.rar").write_bytes(b"x")
        (self.root / "外层.rar").write_bytes(b"x")
        jobs, _ = engine.scan_roots([self.root], {engine.normcase(out)}, out)
        names = [j.base for j in jobs]
        self.assertNotIn("内嵌", names, "输出目录内的包不能被当成新任务")
        self.assertIn("外层", names)

    def test_run_scan_creates_missing_output_dir(self):
        job = self.make_job()
        out = self.root / "新建" / "深层"
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                mock.patch.object(engine, "acquire_run_lock", return_value=None), \
                mock.patch.object(engine, "release_run_lock"), \
                mock.patch.object(engine, "find_7z", return_value="fake-7z"):
            result = engine.run_scan([self.root], "pw", False, lambda: False,
                                     NullReporter(), output_dir=out)
        self.assertEqual("finished", result["outcome"])
        self.assertTrue(out.is_dir(), "输出目录应被自动创建")
        self.assertTrue((out / "内容" / "payload.txt").is_file())

    def test_wrapper_box_kept_when_result_goes_elsewhere(self):
        job = self.make_job(split=True)
        out = self.root / "输出"
        out.mkdir()
        relocated = engine.Job(job.first_volume, job.parent, job.base, job.kind, out)
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                mock.patch.object(engine, "save_state"):
            self.assertEqual("ok", engine.process_job(
                relocated, "pw", True, lambda: False, self.log, "fake", {}))
        self.assertTrue(job.parent.is_dir(),
                        "结果没落在包装箱上一层时，不能删掉用户的分类文件夹")


class LayoutAndSafetyTests(EngineTestBase):
    """结果落位与删除边界。"""

    def test_single_archive_in_subfolder_stays_there(self):
        sub = self.root / "分类"
        sub.mkdir()
        (sub / "solo.rar").write_bytes(b"archive")
        jobs, _ = engine.scan_roots([self.root], set())
        job = next(j for j in jobs if j.base == "solo")
        self.assertEqual(engine.normcase(sub.resolve()), engine.normcase(job.result_parent))
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.assertEqual("ok", self.process(job, delete=True))
        self.assertTrue(sub.is_dir(), "单包所在的分类文件夹不能被当成包装箱删除")
        self.assertTrue((sub / "内容" / "payload.txt").is_file())
        self.assertFalse((self.root / "内容").exists())

    def test_old_style_volumes_past_99_are_collected(self):
        job = self.make_job()
        for i in range(0, 100):
            (self.root / f"sample.r{i:02d}").write_bytes(b"v")
        for i in range(0, 3):
            (self.root / f"sample.s{i:02d}").write_bytes(b"v")
        job = engine.Job(self.root / "sample.rar", self.root, "sample", "split_old", self.root)
        names = {p.name for p in engine.collect_volume_files(job)}
        self.assertIn("sample.s00", names)
        self.assertIn("sample.r99", names)

    def test_split_archive_formats_are_reported(self):
        (self.root / "a.001").write_bytes(b"x")
        (self.root / "a.002").write_bytes(b"x")
        jobs, notices = engine.scan_roots([self.root], set())
        self.assertFalse(jobs)
        self.assertTrue(any(".001" in n for n in notices))

    def test_readonly_archive_can_be_deleted(self):
        job = self.make_job()
        os.chmod(job.first_volume, stat.S_IREAD)
        try:
            with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                    mock.patch.object(engine.time, "sleep"):
                self.assertEqual("ok", self.process(job, delete=True))
        finally:
            if job.first_volume.exists():
                os.chmod(job.first_volume, stat.S_IWRITE)
        self.assertFalse(job.first_volume.exists())


class RepeatRunTests(EngineTestBase):
    """反复运行不应产生垃圾或卡死。"""

    def test_existing_target_is_not_reextracted_every_run(self):
        job = self.make_job()
        (self.root / "内容").mkdir()
        (self.root / "内容" / "old.txt").write_text("old", encoding="utf-8")
        for _ in range(3):
            with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z) as run:
                self.assertEqual("skip", self.process(job, delete=True))
                # 允许预测试和清单（冲突预判需要先验证密码），但绝不能真的解压
                self.assertFalse([c for c in run.call_args_list if c.args[1][0] == "x"])
        self.assertEqual([], [p.name for p in self.root.iterdir() if "解压冲突" in p.name])
        self.assertEqual("old", (self.root / "内容" / "old.txt").read_text(encoding="utf-8"))
        self.assertTrue(job.first_volume.exists())

    def test_empty_result_is_not_reextracted(self):
        job = self.make_job()

        def only_dirs(sevenzip, args, timeout=engine.SUBPROCESS_TIMEOUT, **kwargs):
            if args[0] == "t":
                return 0, "Everything is Ok"
            if args[0] == "l":
                return 0, "----------\nPath = 只有空目录\nAttributes = D\n"
            out = Path(next(a[2:] for a in args if a.startswith("-o")))
            (out / "只有空目录").mkdir(parents=True)
            return 0, "Everything is Ok"

        counts = []
        for _ in range(2):
            calls = {"x": 0}

            def counting(sevenzip, args, timeout=engine.SUBPROCESS_TIMEOUT, **kwargs):
                if args[0] == "x":
                    calls["x"] += 1
                return only_dirs(sevenzip, args, timeout, **kwargs)

            with mock.patch.object(engine, "run_7z", side_effect=counting):
                self.assertEqual("skip", self.process(job))
            counts.append(calls["x"])
        self.assertEqual([1, 0], counts)
        self.assertTrue(job.first_volume.exists())

    def test_interrupted_delete_is_completed_next_run(self):
        job = self.make_job(split=True)
        (job.parent / "sample.part3.rar").write_bytes(b"third")
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                self.occupied({"sample.part3.rar"}), \
                mock.patch.object(engine.time, "sleep"):
            self.assertEqual("partial", self.process(job, delete=True))
        self.assertTrue(job.first_volume.exists())
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.assertEqual("ok", self.process(job, delete=True))
        self.assertFalse(job.first_volume.exists())
        self.assertFalse((job.parent / "sample.part2.rar").exists())


class StateMaintenanceTests(EngineTestBase):
    """state.json 的升级与瘦身。"""

    def test_prune_archives_entry_but_keeps_target(self):
        gone = self.root / "gone"
        gone.mkdir()
        target = self.root / "结果"
        target.mkdir()
        manifest = {f"f{i}.bin": {"size": 10, "sha256": "a" * 64} for i in range(200)}
        state = {engine.normcase(gone / "old.rar"): {
            "version": 2, "size": 10, "target": str(target),
            "volumes": {"v": {"size": 10, "sha256": "b" * 64}}, "manifest": manifest}}
        self.assertTrue(engine.prune_state(state))
        entry = state[engine.normcase(gone / "old.rar")]
        self.assertTrue(entry["archived"])
        self.assertEqual(str(target), entry["target"])
        self.assertNotIn("manifest", entry)

    def test_prune_keeps_entry_when_parent_unreachable(self):
        state = {r"z:\offline\old.rar": {
            "version": engine.STATE_VERSION, "target": r"z:\offline\out",
            "volumes": {}, "summary": {}}}
        engine.prune_state(state)
        self.assertIn(r"z:\offline\old.rar", state)

    def test_prune_archives_when_folder_gone_but_drive_alive(self):
        if not Path(self.root.drive + "\\").is_dir():
            self.skipTest("当前盘符不可达")
        missing = Path(self.root.drive + "\\__no_such_dir__") / "old.rar"
        if missing.parent.exists():
            self.skipTest("测试路径意外存在")
        state = {engine.normcase(missing): {
            "size": 1, "target": str(self.root / "__结果不存在__")}}
        self.assertTrue(engine.prune_state(state))
        entry = state[engine.normcase(missing)]
        self.assertTrue(entry["archived"])
        self.assertEqual(engine.STATE_VERSION, entry["version"])

    def test_prune_is_idempotent(self):
        gone = self.root / "gone"
        gone.mkdir()
        state = {engine.normcase(gone / "a.rar"): {
            "version": 2, "size": 1, "target": str(self.root),
            "volumes": {}, "manifest": {"x": {"size": 1, "sha256": "a" * 64}}}}
        self.assertTrue(engine.prune_state(state))
        self.assertFalse(engine.prune_state(state))

    def test_v2_manifest_migrates_to_v3_summary(self):
        target = self.root / "结果"
        target.mkdir()
        (target / "a.txt").write_bytes(b"data")
        manifest = {str(p.relative_to(target)): engine._fingerprint(p)
                    for p in target.rglob("*") if p.is_file()}
        job = self.make_job()
        state = {engine.normcase(job.first_volume): {
            "version": 2, "size": job.first_volume.stat().st_size, "target": str(target),
            "volumes": {engine.normcase(job.first_volume):
                        engine._fingerprint(job.first_volume)},
            "manifest": manifest}}
        self.assertTrue(engine.migrate_state(state))
        entry = state[engine.normcase(job.first_volume)]
        self.assertEqual(engine.STATE_VERSION, entry["version"])
        self.assertNotIn("manifest", entry)
        with mock.patch.object(engine, "run_7z") as run:
            self.assertEqual("skip", self.process(job, state=state))
            run.assert_not_called()

    def test_prune_and_migrate_both_run_in_one_pass(self):
        """prune 有改动时不能短路掉 migrate，否则 v2 记录要多跑一轮才升级。"""
        gone_dir = self.root / "gone"
        gone_dir.mkdir()
        stale = self.root / "旧结果"
        stale.mkdir()
        live_target = self.root / "现役结果"
        live_target.mkdir()
        (live_target / "a.bin").write_bytes(b"data")
        keep = self.root / "keep.rar"
        keep.write_bytes(b"k" * 50)

        state = {
            # 原包已删 → prune 会处理
            engine.normcase(gone_dir / "old.rar"): {
                "version": 2, "size": 1, "target": str(stale),
                "volumes": {}, "manifest": {"a": {"size": 1, "sha256": "a" * 64}}},
            # 原包仍在的 v2 记录 → migrate 应该处理
            engine.normcase(keep): {
                "version": 2, "size": 50, "target": str(live_target),
                "volumes": {engine.normcase(keep): engine._fingerprint(keep)},
                "manifest": {"a.bin": engine._fingerprint(live_target / "a.bin")}},
        }
        engine.STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(engine, "acquire_run_lock", return_value=None), \
                mock.patch.object(engine, "release_run_lock"), \
                mock.patch.object(engine, "find_7z", return_value="fake-7z"):
            engine.run_scan([self.root], "pw", False, lambda: False, NullReporter())
        saved = json.loads(engine.STATE_FILE.read_text(encoding="utf-8"))
        entry = saved[engine.normcase(keep)]
        self.assertEqual(engine.STATE_VERSION, entry["version"],
                         "prune 有改动时 migrate 也必须执行")
        self.assertNotIn("manifest", entry)

    def test_pending_delete_is_cleared_after_successful_cleanup(self):
        job = self.make_job(split=True)
        (job.parent / "sample.part3.rar").write_bytes(b"third")
        key = engine.normcase(job.first_volume)
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                self.occupied({"sample.part3.rar"}), \
                mock.patch.object(engine.time, "sleep"):
            self.assertEqual("partial", self.process(job, delete=True))
        self.assertTrue(self.state[key].get("pending_delete"))
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.assertEqual("ok", self.process(job, delete=True))
        self.assertNotIn("pending_delete", self.state[key])


class RunLockTests(EngineTestBase):
    def test_second_instance_is_rejected(self):
        lock = engine.acquire_run_lock()
        self.assertIsNotNone(lock)
        try:
            with self.assertRaises(RuntimeError):
                engine.acquire_run_lock()
        finally:
            engine.release_run_lock(lock)
        again = engine.acquire_run_lock()
        self.assertIsNotNone(again)
        engine.release_run_lock(again)


class OutputDirEqualsRootTests(EngineTestBase):
    """输出目录正好等于扫描根：首轮正常，次轮只应命中缓存跳过，
    绝不能把刚解压出来的结果目录当成新任务再处理一遍。"""

    def test_second_run_only_skips_and_creates_no_new_task(self):
        (self.root / "包.rar").write_bytes(b"archive")
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                mock.patch.object(engine, "acquire_run_lock", return_value=None), \
                mock.patch.object(engine, "release_run_lock"), \
                mock.patch.object(engine, "find_7z", return_value="fake-7z"):
            first = engine.run_scan([self.root], "pw", False, lambda: False,
                                    NullReporter(), output_dir=self.root)
            self.assertEqual(1, first["ok"], first)
            second = engine.run_scan([self.root], "pw", False, lambda: False,
                                     NullReporter(), output_dir=self.root)
            third = engine.run_scan([self.root], "pw", False, lambda: False,
                                    NullReporter(), output_dir=self.root)
        # 第二轮/第三轮都只应命中同一份缓存的跳过，不应出现新解压
        for run in (second, third):
            self.assertEqual(0, run["ok"], run)
            # 演练模式下原包还在、结果也在，唯一合法结果就是「1 个任务被缓存跳过」。
            # 若结果目录被当成新任务，skip 会变成 2，故这里可以精确断言。
            self.assertEqual(1, run["skip"], f"不应把结果目录当新任务: {run}")
        self.assertTrue((self.root / "内容" / "payload.txt").is_file())
        # 结果目录里不应冒出一层套娃（说明被当新任务重解压过）
        self.assertFalse((self.root / "内容" / "内容").exists())


class ArchivedRecordTests(EngineTestBase):
    """archived 瘦记录（volumes/summary 皆空）绝不能当成有效缓存触发删除。"""

    def test_archived_entry_never_deletes_redownloaded_archive(self):
        job = self.make_job()
        old_result = self.root / "内容"
        old_result.mkdir()
        (old_result / "old.txt").write_text("旧结果", encoding="utf-8")
        self.state[engine.normcase(job.first_volume)] = {
            "version": engine.STATE_VERSION,
            "archived": True,
            "target": str(old_result),
            "volumes": {},
            "summary": {},
        }
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z) as run:
            status = self.process(job, delete=True)
        self.assertEqual("skip", status, "目标已存在时应走冲突保护")
        self.assertTrue(job.first_volume.exists(), "重下的原包不能被删")
        self.assertEqual("旧结果", (old_result / "old.txt").read_text(encoding="utf-8"))
        self.assertTrue(run.called, "archived 记录不能命中缓存，必须重新走流程")

    def test_archived_entry_allows_fresh_flow_after_old_result_removed(self):
        job = self.make_job()
        old_result = self.root / "内容"
        old_result.mkdir()
        (old_result / "old.txt").write_text("旧结果", encoding="utf-8")
        self.state[engine.normcase(job.first_volume)] = {
            "version": engine.STATE_VERSION,
            "archived": True,
            "target": str(old_result),
            "volumes": {},
            "summary": {},
        }
        shutil.rmtree(old_result)  # 用户把旧结果移走了
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            status = self.process(job, delete=True)
        self.assertEqual("ok", status)
        self.assertTrue((self.root / "内容" / "payload.txt").is_file())
        self.assertFalse(job.first_volume.exists(), "全新验证后应正常删除原包")


class ClassifyErrorTests(unittest.TestCase):
    """7z 输出 → 中文原因的映射（引号密码的兜底分类在这里锁住）。"""

    def test_known_messages(self):
        cases = [
            ("Wrong password", "密码错误"),
            ("ERROR: Missing volume : set.part2.rar", "分卷缺失"),
            ("Command Line Error:\nCannot find archive name",
             "7z 命令行参数错误（密码可能含特殊字符）"),
            ("CRC Failed in file.bin", "数据损坏（CRC 校验失败）"),
            ("Unsupported Method", "格式不支持"),
            # S-6：带 encrypted 字样的输出要先按密码问题分类，不能落进「格式不支持」
            ("Unsupported method for encrypted data", "密码错误或需要密码"),
            ("Enter password:", "密码错误或需要密码"),
        ]
        for output, expected in cases:
            with self.subTest(output=output):
                self.assertEqual(expected, engine.classify_error(output))

    def test_empty_output_falls_back(self):
        self.assertEqual("失败（原因未知）", engine.classify_error(""))
        self.assertEqual("失败（原因未知）", engine.classify_error("   \n  "))

    def test_unknown_output_keeps_tail(self):
        self.assertIn("最后一行关键信息",
                      engine.classify_error("第一行\n第二行\n最后一行关键信息"))


class LoadStateCorruptionTests(EngineTestBase):
    """state.json 损坏时要留 .bak 现场，而不是静默清空。"""

    def test_broken_json_is_backed_up(self):
        state_file = Path(engine.STATE_FILE)
        state_file.write_text("{ 这不是合法 JSON", encoding="utf-8")
        self.assertEqual({}, engine.load_state())
        backup = state_file.with_suffix(".bak")
        self.assertTrue(backup.is_file(), "损坏的 state.json 应被另存为 .bak")
        self.assertIn("不是合法 JSON", backup.read_text(encoding="utf-8"))
        self.assertFalse(state_file.exists(), "原文件应已被移走，避免被覆盖")

    def test_non_dict_json_is_backed_up(self):
        state_file = Path(engine.STATE_FILE)
        state_file.write_text("[1, 2, 3]", encoding="utf-8")
        self.assertEqual({}, engine.load_state())
        self.assertTrue(state_file.with_suffix(".bak").is_file())

    def test_missing_file_returns_empty_without_backup(self):
        state_file = Path(engine.STATE_FILE)
        if state_file.exists():
            state_file.unlink()
        self.assertEqual({}, engine.load_state())
        self.assertFalse(state_file.with_suffix(".bak").exists())

    def test_repeated_corruption_keeps_both_snapshots(self):
        """连续两次损坏：.bak 存第二次、.bak.1 存第一次的原始内容，互不顶掉。"""
        state_file = Path(engine.STATE_FILE)
        backup = state_file.with_suffix(".bak")
        state_file.write_text("{ 第一次损坏", encoding="utf-8")
        self.assertEqual({}, engine.load_state())
        state_file.write_text("{ 第二次损坏", encoding="utf-8")
        self.assertEqual({}, engine.load_state())
        self.assertEqual("{ 第二次损坏", backup.read_text(encoding="utf-8"))
        self.assertEqual("{ 第一次损坏",
                         Path(f"{backup}.1").read_text(encoding="utf-8"))

    def test_rotation_keeps_only_latest_three(self):
        state_file = Path(engine.STATE_FILE)
        backup = state_file.with_suffix(".bak")
        for i in range(1, 5):
            state_file.write_text(f"{{ 第{i}次损坏", encoding="utf-8")
            self.assertEqual({}, engine.load_state())
        self.assertEqual(["{ 第4次损坏", "{ 第3次损坏", "{ 第2次损坏"],
                         [p.read_text(encoding="utf-8")
                          for p in (backup, Path(f"{backup}.1"), Path(f"{backup}.2"))])
        self.assertFalse(Path(f"{backup}.3").exists(), "最旧的一份应被丢弃")
        self.assertFalse(Path(f"{backup}.tmp").exists(), "暂存名不应残留")

    def test_rotation_failure_falls_back_to_plain_backup(self):
        """轮换挪不动时退回原行为：照样留 .bak、返回空表，且不顶掉没腾走的旧现场。"""
        state_file = Path(engine.STATE_FILE)
        backup = state_file.with_suffix(".bak")
        backup.write_text("旧现场A", encoding="utf-8")
        Path(f"{backup}.1").write_text("旧现场B", encoding="utf-8")
        state_file.write_text("{ 新损坏", encoding="utf-8")
        real_replace = os.replace

        def stuck_slot(src, dst):
            if str(dst).endswith(".bak.2"):
                raise PermissionError("slot locked")
            return real_replace(src, dst)

        with mock.patch.object(engine.os, "replace", side_effect=stuck_slot):
            self.assertEqual({}, engine.load_state())
        self.assertFalse(state_file.exists(), "原文件仍应被移走")
        self.assertEqual("{ 新损坏", backup.read_text(encoding="utf-8"))
        self.assertEqual("旧现场B", Path(f"{backup}.1").read_text(encoding="utf-8"),
                         "挪不动时不能拿 .bak 顶掉还没腾走的 .bak.1")


@unittest.skipUnless(engine.find_7z(), "需要本机 7-Zip")
class Real7zIntegrationTest(unittest.TestCase):
    def test_encrypted_archive_and_cached_second_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source" / "内容"
            source.mkdir(parents=True)
            (source / "中文文件.txt").write_text("集成测试", encoding="utf-8")
            archive = root / "sample.rar"
            # 7-Zip 不能创建 RAR；它按文件内容识别，因此用 7z 内容测试完整调用链。
            created = subprocess.run(
                [engine.find_7z(), "a", "-p测试密码", "-t7z", "-mx=0", str(archive), str(source)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
            self.assertEqual(0, created.returncode, created.stdout.decode("utf-8", "replace"))
            shutil.rmtree(root / "source")
            with mock.patch.object(engine, "STATE_FILE", root / "state.json"), \
                    mock.patch.object(engine, "LOG_DIR", root / "logs"), \
                    mock.patch.object(engine, "HASHCACHE_FILE", root / "hashcache.json"), \
                    mock.patch.object(engine, "TARGETS_FILE", root / "targets.txt"):
                first = engine.run_scan([root], "测试密码", False, lambda: False, NullReporter())
                self.assertEqual(1, first["ok"], first)
                self.assertEqual("集成测试", (root / "内容" / "中文文件.txt").read_text(encoding="utf-8"))
                second = engine.run_scan([root], "测试密码", False, lambda: False, NullReporter())
                self.assertEqual(1, second["skip"], second)
                self.assertTrue(archive.exists())

    def test_progress_callback_receives_percent(self):
        """解压时要能拿到百分比进度（7z 对快包只输出 2~3 条，阈值不要设高）。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "src" / "内容"
            source.mkdir(parents=True)
            # 用较大体积确保 7z 至少吐一条百分比行
            (source / "big.bin").write_bytes(b"x" * (8 * 1024 * 1024))
            archive = root / "big.7z"
            created = subprocess.run(
                [engine.find_7z(), "a", "-t7z", "-mx=1", str(archive), str(source)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180)
            self.assertEqual(0, created.returncode)
            shutil.rmtree(root / "src")
            seen = []
            rc, _ = engine.run_7z(
                engine.find_7z(),
                ["x", "-y", "-bsp1", f"-o{root / 'out'}", str(archive)],
                on_progress=seen.append)
            self.assertEqual(0, rc)
            self.assertGreaterEqual(len(seen), 1, f"应至少收到一次进度回调，实际 {seen}")
            self.assertTrue(all(0 <= p <= 100 for p in seen), f"百分比越界: {seen}")


class EmptyBoxCleanupTests(EngineTestBase):
    """「清理空包装箱」开关：默认行为不变；勾选后连空了的下载子文件夹一起删。"""

    def _split_job_in_box(self, out: Path):
        """模拟迅雷布局：数字子文件夹里的一套分卷 + 统一输出目录。"""
        box = self.root / "71001"
        box.mkdir()
        first = box / "sample.part1.rar"
        first.write_bytes(b"first")
        (box / "sample.part2.rar").write_bytes(b"second")
        return engine.Job(first, box, "sample", "split_new", out, root=self.root)

    @staticmethod
    def _run(job, out, clean_boxes):
        with mock.patch.object(engine, "run_7z", side_effect=EngineTestBase.successful_7z), \
                mock.patch.object(engine, "save_state"):
            status = engine.process_job(job, "pw", True, lambda: False, NullReporter(),
                                        "fake", {}, clean_boxes=clean_boxes)
        return status

    def test_default_keeps_box_when_result_goes_elsewhere(self):
        out = self.root / "输出"
        out.mkdir()
        job = self._split_job_in_box(out)
        self.assertEqual("ok", self._run(job, out, clean_boxes=False))
        self.assertTrue(job.parent.is_dir(),
                        "不勾选时保持原行为：指定输出目录后包装箱保留")

    def test_clean_boxes_removes_empty_box_with_output_dir(self):
        out = self.root / "输出"
        out.mkdir()
        job = self._split_job_in_box(out)
        self.assertEqual("ok", self._run(job, out, clean_boxes=True))
        self.assertFalse(job.parent.is_dir(), "删完原包后空了的包装箱应被清理")
        self.assertTrue((out / "内容" / "payload.txt").is_file())
        self.assertTrue(out.is_dir())

    def test_clean_boxes_keeps_box_with_other_files(self):
        out = self.root / "输出"
        out.mkdir()
        job = self._split_job_in_box(out)
        (job.parent / "其他文件.txt").write_bytes(b"keep me")
        self.assertEqual("ok", self._run(job, out, clean_boxes=True))
        self.assertTrue(job.parent.is_dir(), "还有别的文件的文件夹绝不能删")
        self.assertTrue((job.parent / "其他文件.txt").is_file())

    def test_clean_boxes_removes_single_box_with_output_dir(self):
        out = self.root / "输出"
        out.mkdir()
        box = self.root / "71002"
        box.mkdir()
        first = box / "solo.rar"
        first.write_bytes(b"archive")
        job = engine.Job(first, box, "solo", "single", out, root=self.root)
        self.assertEqual("ok", self._run(job, out, clean_boxes=True))
        self.assertFalse(job.parent.is_dir(), "单包的空包装箱同样清理")
        self.assertTrue((out / "内容" / "payload.txt").is_file())

    def test_clean_boxes_keeps_single_result_folder(self):
        # 单包原地解压：结果就落在该文件夹里，它不是包装箱。
        sub = self.root / "分类"
        sub.mkdir()
        first = sub / "solo.rar"
        first.write_bytes(b"archive")
        job = engine.Job(first, sub, "solo", "single", sub, root=self.root)
        self.assertEqual("ok", self._run(job, sub, clean_boxes=True))
        self.assertTrue(sub.is_dir(), "结果所在地绝不能被清理")
        self.assertTrue((sub / "内容" / "payload.txt").is_file())

    def test_clean_boxes_never_deletes_scan_root(self):
        out = self.root / "输出"
        out.mkdir()
        first = self.root / "loose.rar"   # 压缩包直接散落在扫描根目录
        first.write_bytes(b"archive")
        job = engine.Job(first, self.root, "loose", "single", out, root=self.root)
        self.assertEqual("ok", self._run(job, out, clean_boxes=True))
        self.assertTrue(self.root.is_dir(), "扫描根目录永远保留")
        self.assertFalse(first.exists())

    def test_run_scan_passes_clean_boxes_through(self):
        """整条链路：run_scan 把开关传给 process_job，包装箱真的消失。"""
        out = self.root / "输出"
        box = self.root / "71001"
        box.mkdir()
        (box / "sample.part1.rar").write_bytes(b"first")
        (box / "sample.part2.rar").write_bytes(b"second")
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                mock.patch.object(engine, "acquire_run_lock", return_value=None), \
                mock.patch.object(engine, "release_run_lock"), \
                mock.patch.object(engine, "find_7z", return_value="fake-7z"):
            result = engine.run_scan([self.root], "pw", True, lambda: False,
                                     NullReporter(), output_dir=out,
                                     clean_boxes=True)
        self.assertEqual("finished", result["outcome"])
        self.assertEqual(1, result["ok"])
        self.assertFalse(box.is_dir(), "run_scan 应把清理开关传给 process_job")


class RemoveTreeTests(unittest.TestCase):
    """G-5：rmtree 优先走 onexc（3.12 已弃用 onerror、3.14 将移除），老版本回退 onerror。"""

    @staticmethod
    def _make_tree(root: Path) -> Path:
        d = root / "tree"
        d.mkdir(parents=True)
        (d / "a.txt").write_bytes(b"a")
        ro = d / "ro.txt"
        ro.write_bytes(b"ro")
        os.chmod(ro, stat.S_IREAD)
        return d

    @staticmethod
    def _unlock(d: Path) -> None:
        ro = d / "ro.txt"
        if d.exists() and ro.exists():
            os.chmod(ro, stat.S_IWRITE)

    def test_onexc_path_has_no_deprecation_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_tree(Path(tmp))
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", DeprecationWarning)
                    engine._remove_tree(d)  # 3.12 下若走 onerror 会立刻被 warning 炸掉
            finally:
                self._unlock(d)
            self.assertFalse(d.exists(), "含只读文件的树应被完整删除")

    def test_type_error_falls_back_to_onerror(self):
        real_rmtree = shutil.rmtree

        def fake(path, **kwargs):
            if "onexc" in kwargs:  # 模拟没有 onexc 参数的旧版 Python
                raise TypeError("unexpected keyword argument 'onexc'")
            return real_rmtree(path, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            d = self._make_tree(Path(tmp))
            try:
                with mock.patch.object(engine.shutil, "rmtree", side_effect=fake):
                    engine._remove_tree(d)
            finally:
                self._unlock(d)
            self.assertFalse(d.exists(), "回退 onerror 后含只读文件的树仍应被删除")


class ProgressLineTests(unittest.TestCase):
    """G-1：真实 7z 的「100% 260 - src\\f259.bin」式进度行必须能匹配。"""

    def test_real_7z_progress_lines_match(self):
        for line, want in (("100% 260 - src\\f259.bin", 100),
                           (" 45%", 45),
                           ("100%", 100),
                           ("  7% 3 - src\\中文.bin", 7)):
            m = engine.PROGRESS_LINE_RE.match(line)
            self.assertIsNotNone(m, f"应匹配进度行: {line!r}")
            self.assertEqual(want, min(100, int(m.group(1))))

    def test_non_progress_lines_do_not_match(self):
        for line in ("src\\f259.bin", "Extracting  file.txt", " 45x", "45%off",
                     "Everything is Ok"):
            self.assertIsNone(engine.PROGRESS_LINE_RE.match(line), f"不应匹配: {line!r}")


class _FakeStdout:
    def __init__(self, chunks: list[bytes]):
        self._chunks = list(chunks)

    def read(self, size: int) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""

    def close(self) -> None:
        pass


class _FakeProc:
    def __init__(self, chunks: list[bytes]):
        self.stdout = _FakeStdout(chunks)

    def wait(self, timeout=None) -> int:
        return 0

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


class StreamingDecodeTests(unittest.TestCase):
    """G-2：流式分支按增量解码，块边界劈开的多字节字符不能变乱码。"""

    def test_multibyte_char_split_across_chunks_survives(self):
        name = "中文文件名测试.txt"
        data = b"Path = " + name.encode("utf-8") + b"\r\nEverything is Ok\r\n"
        cut = 7 + 2  # 切在「中」字（3 字节 UTF-8）的中间
        chunks = [data[:cut], data[cut:]]
        with mock.patch.object(engine.subprocess, "Popen", return_value=_FakeProc(chunks)):
            rc, out = engine.run_7z("7z", ["t", "x.7z"], on_progress=lambda pct: None)
        self.assertEqual(0, rc)
        self.assertIn(name, out, "劈在块边界的多字节字符应完整解出")
        self.assertIn("Everything is Ok", out)


class UnreadableStateTests(EngineTestBase):
    """G-4：state.json 读不出来时先留 .bak 再抛错，本轮按 failed 收尾。"""

    def test_load_state_raises_and_keeps_original_intact(self):
        state_file = Path(engine.STATE_FILE)
        payload = json.dumps({"keep": {"version": 3}}, ensure_ascii=False)
        state_file.write_text(payload, encoding="utf-8")
        real_open = builtins.open

        def blocked(file, *args, **kwargs):
            if os.path.normcase(str(file)) == os.path.normcase(str(state_file)):
                raise PermissionError("occupied")
            return real_open(file, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=blocked):
            with self.assertRaises(RuntimeError) as ctx:
                engine.load_state()
        self.assertIn("无法读取", str(ctx.exception))
        self.assertEqual(payload, state_file.read_text(encoding="utf-8"),
                         "原文件必须原封不动，绝不能被空表覆盖")

    def test_backup_attempted_before_raise(self):
        state_file = Path(engine.STATE_FILE)
        payload = json.dumps({"keep": {"version": 3}}, ensure_ascii=False)
        state_file.write_text(payload, encoding="utf-8")
        real_open = builtins.open

        def blocked_text_read(file, *args, **kwargs):
            # 只拦「按文本读」的那一次：模拟文件能按字节复制、按文本打开就报错的半可用状态
            if os.path.normcase(str(file)) == os.path.normcase(str(state_file)) \
                    and kwargs.get("encoding"):
                raise PermissionError("occupied")
            return real_open(file, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=blocked_text_read):
            with self.assertRaises(RuntimeError):
                engine.load_state()
        backup = state_file.with_suffix(".bak")
        self.assertTrue(backup.is_file(), "抛错前应先把原文件另存为 .bak")
        self.assertEqual(payload, backup.read_text(encoding="utf-8"))

    def _blocked_open(self, *, text_only: bool):
        """模拟 state.json 被占用；text_only=True 时只拦按文本读（仍能按字节复制）。"""
        state_file = os.path.normcase(str(engine.STATE_FILE))
        real_open = builtins.open

        def fake(file, *args, **kwargs):
            if os.path.normcase(str(file)) == state_file \
                    and (kwargs.get("encoding") or not text_only):
                raise PermissionError("occupied")
            return real_open(file, *args, **kwargs)
        return mock.patch("builtins.open", side_effect=fake)

    def test_unreadable_backup_also_rotates(self):
        """读不出来的分支同样轮换：旧 .bak 挪成 .bak.1，原文件原封不动。"""
        state_file = Path(engine.STATE_FILE)
        backup = state_file.with_suffix(".bak")
        backup.write_text("上一次的现场", encoding="utf-8")
        payload = json.dumps({"keep": {"version": 3}}, ensure_ascii=False)
        state_file.write_text(payload, encoding="utf-8")
        with self._blocked_open(text_only=True), self.assertRaises(RuntimeError):
            engine.load_state()
        self.assertEqual(payload, backup.read_text(encoding="utf-8"))
        self.assertEqual("上一次的现场", Path(f"{backup}.1").read_text(encoding="utf-8"))
        self.assertEqual(payload, state_file.read_text(encoding="utf-8"))

    def test_failed_copy_does_not_push_out_old_backups(self):
        """复制失败就不轮换：连续几轮读不出来，旧现场也不会被一格格挤掉。"""
        state_file = Path(engine.STATE_FILE)
        backup = state_file.with_suffix(".bak")
        slots = [backup, Path(f"{backup}.1"), Path(f"{backup}.2")]
        for i, p in enumerate(slots):
            p.write_text(f"现场{i}", encoding="utf-8")
        state_file.write_text("{}", encoding="utf-8")
        with self._blocked_open(text_only=False):
            for _ in range(3):
                with self.assertRaises(RuntimeError):
                    engine.load_state()
        self.assertEqual(["现场0", "现场1", "现场2"],
                         [p.read_text(encoding="utf-8") for p in slots])

    def test_run_scan_aborts_and_never_saves_state(self):
        self.make_job()
        with mock.patch.object(engine, "load_state",
                               side_effect=RuntimeError("state.json 无法读取（可能被其他程序占用）")), \
                mock.patch.object(engine, "save_state") as save, \
                mock.patch.object(engine, "acquire_run_lock", return_value=None), \
                mock.patch.object(engine, "release_run_lock") as release, \
                mock.patch.object(engine, "find_7z", return_value="fake-7z"):
            result = engine.run_scan([self.root], "pw", False, lambda: False, NullReporter())
        self.assertEqual("failed", result["outcome"])
        self.assertEqual(0, result["ok"] + result["skip"] + result["partial"])
        save.assert_not_called()
        release.assert_called_once()


class StopDuringFingerprintTests(EngineTestBase):
    """G-3：哈希阶段要响应「停止」；中断一律按用户停止收尾，不写成功 state、不删原包。"""

    @staticmethod
    def _stop_after(n: int):
        calls = {"n": 0}

        def stop() -> bool:
            calls["n"] += 1
            return calls["n"] > n

        return stop

    def test_stop_during_cached_tree_verify_keeps_everything(self):
        job = self.make_job()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.assertEqual("ok", self.process(job))  # 先建立缓存记录
        key = engine.normcase(job.first_volume)
        before = json.loads(json.dumps(self.state[key]))
        self.log.item_end = mock.Mock()
        with mock.patch.object(engine, "run_7z") as run:
            status = self.process(job, state=self.state, stop=self._stop_after(2))
        self.assertEqual("skip", status)
        self.assertTrue(job.first_volume.exists(), "原包必须保留")
        self.assertEqual(before, self.state[key], "中断路径不得改动成功记录")
        run.assert_not_called()
        self.assertIn("停止", self.log.item_end.call_args.args[2])

    def test_stop_during_fresh_result_verify_writes_no_state(self):
        job = self.make_job()
        key = engine.normcase(job.first_volume)
        self.log.item_end = mock.Mock()
        # 新解压流程里 stop 依次经过：卷指纹 → 任务起步 → 预测试后 → 结果树逐文件 → 块内；
        # 阈值 4 = 在结果树哈希中途触发
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            status = self.process(job, stop=self._stop_after(4))
        self.assertEqual("skip", status)
        self.assertTrue(job.first_volume.exists(), "原包必须保留")
        self.assertNotIn(key, self.state, "中断路径不得写入成功记录")
        self.assertTrue((self.root / "内容" / "payload.txt").is_file(),
                        "已解出的结果保留供人工确认")


class ConflictDirSkipTests(EngineTestBase):
    """S-3b：冲突保留目录（__解压冲突_）里的嵌套包不能被当成新任务。"""

    def test_scan_skips_conflict_keep_directories(self):
        keep = self.root / "xx__解压冲突_123456_abcdef"
        keep.mkdir()
        (keep / "nested.rar").write_bytes(b"x")
        (self.root / "outer.rar").write_bytes(b"x")
        jobs, _ = engine.scan_roots([self.root], set())
        names = [j.base for j in jobs]
        self.assertNotIn("nested", names, "冲突保留目录不应被扫描")
        self.assertIn("outer", names)
        self.assertEqual("__解压冲突_", engine.CONFLICT_PREFIX)


class UnsafeEntryPathTests(EngineTestBase):
    """S-4：清单条目含盘符/UNC/根相对/.. 时，解压开始前就拒绝（纵深防御）。"""

    def test_unsafe_path_table(self):
        B = chr(92)  # 反斜杠，避免源码里的转义歧义
        cases = {
            "..\\evil.txt": True,
            "src\\..\\..\\x": True,
            "C:\\abs.txt": True,
            "D:rel.txt": True,
            "\\\\srv\\share\\x": True,
            # 归档根相对路径：单个前导分隔符在 Windows 上按当前盘根解析，
            # 不是解压目标内的相对名，必须拦（否则会写到目标目录之外）。
            B + "evil.txt": True,
            "/evil.txt": True,
            B + "src" + B + "evil.txt": True,
            "/src/evil.txt": True,
            # 设备命名空间（\\\\?\\ 已由 UNC 分支覆盖，这里补 //?/ 形式）
            "//?/C:/x": True,
            "normal.txt": False,
            "src\\normal.txt": False,
            "..something.txt": False,  # 「..」必须整段匹配，点开头的文件名不误伤
            "a..b\\file": False,
            "": False,                 # 空条目不算可疑（由别处为空清单处理）
            "   ": False,
        }
        for rel, want in cases.items():
            with self.subTest(rel=rel):
                self.assertEqual(want, engine._unsafe_entry_path(rel))

    def test_root_relative_entry_blocks_extraction(self):
        """归档根相对路径（\\evil.txt）必须在解压前被拒，不能写到目标之外。"""
        job = self.make_job()

        def root_relative_list(sevenzip, args, timeout=engine.SUBPROCESS_TIMEOUT, **kwargs):
            if args[0] == "t":
                return 0, "Everything is Ok"
            if args[0] == "l":
                return 0, ("----------\nPath = \\evil.txt\nAttributes = A\n\n"
                           "Path = 正常.txt\nAttributes = A\n")
            raise AssertionError("发现根相对条目后绝不能再走到解压这一步")

        self.log.item_end = mock.Mock()
        with mock.patch.object(engine, "run_7z", side_effect=root_relative_list):
            status = self.process(job)
        self.assertEqual("skip", status)
        self.assertTrue(job.first_volume.exists())
        self.assertEqual([], [p for p in self.root.iterdir()
                              if p.name.startswith("__unpack_tmp_")],
                         "拒绝解压时连暂存目录都不该建")
        detail = self.log.item_end.call_args.args[2]
        self.assertIn("可疑路径", detail)

    def test_unsafe_entries_block_extraction(self):
        job = self.make_job()

        def evil_list(sevenzip, args, timeout=engine.SUBPROCESS_TIMEOUT, **kwargs):
            if args[0] == "t":
                return 0, "Everything is Ok"
            if args[0] == "l":
                return 0, ("----------\nPath = ..\\evil.txt\nAttributes = A\n\n"
                           "Path = C:\\abs.txt\nAttributes = A\n")
            raise AssertionError("发现可疑条目后绝不能再走到解压这一步")

        self.log.item_end = mock.Mock()
        with mock.patch.object(engine, "run_7z", side_effect=evil_list):
            status = self.process(job)
        self.assertEqual("skip", status)
        self.assertTrue(job.first_volume.exists())
        self.assertEqual([], [p for p in self.root.iterdir()
                              if p.name.startswith("__unpack_tmp_")],
                         "拒绝解压时连暂存目录都不该建")
        detail = self.log.item_end.call_args.args[2]
        self.assertIn("可疑路径", detail)
        self.assertIn("evil.txt", detail)


class CliArgTests(unittest.TestCase):
    """S-5/S-8：命令行参数的输入校验。"""

    def setUp(self):
        # 本机若真设了 UNPACK_PASSWORD，它会盖过 --password：用例拿到意料之外的密码，
        # 甚至绕过校验去真跑一轮扫描。每个用例都从「没设」开始，需要时自己设。
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("UNPACK_PASSWORD", None)

    def _use_env(self, value: str | None) -> None:
        if value is None:
            os.environ.pop("UNPACK_PASSWORD", None)
        else:
            os.environ["UNPACK_PASSWORD"] = value

    def _password_file(self, data: bytes) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "pw.txt"
        path.write_bytes(data)
        return str(path)

    def _effective_password(self, *args: str, env: str | None = None) -> str:
        """跑一遍 main()（不真扫描），返回最终交给 run_scan 的密码。"""
        self._use_env(env)
        with mock.patch.object(engine, "run_scan",
                               return_value={"outcome": "finished"}) as run:
            self.assertEqual(0, engine.main([*args, "--root", r"D:\somewhere"]))
        return run.call_args.args[1]

    def _rejected(self, *args: str, env: str | None = None) -> str:
        """main() 必须以参数错误退出、绝不进入扫描；返回 stderr 文本。"""
        self._use_env(env)
        err = io.StringIO()
        with mock.patch.object(engine, "run_scan") as run, \
                contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            engine.main([*args, "--root", r"D:\somewhere"])
        self.assertEqual(2, ctx.exception.code)
        run.assert_not_called()
        return err.getvalue()

    def test_password_file_beats_env_and_flag(self):
        pw_file = self._password_file(b"from-file\r\n")
        self.assertEqual("from-file", self._effective_password(
            "--password", "from-flag", "--password-file", pw_file, env="from-env"))

    def test_env_beats_password_flag(self):
        self.assertEqual("from-env", self._effective_password(
            "--password", "from-flag", env="from-env"))

    def test_password_flag_still_works_and_empty_env_counts_as_unset(self):
        self.assertEqual("from-flag", self._effective_password("--password", "from-flag"))
        self.assertEqual("from-flag",
                         self._effective_password("--password", "from-flag", env=""))

    def test_password_file_uses_first_line_only(self):
        # 记事本另存的 UTF-8 带 BOM；只去行尾换行，密码里的空格原样保留
        pw_file = self._password_file(
            codecs.BOM_UTF8 + " 密 码 \r\n第二行\n".encode("utf-8"))
        self.assertEqual(" 密 码 ", self._effective_password("--password-file", pw_file))

    def test_missing_or_empty_password_file_is_rejected(self):
        missing = str(Path(self._password_file(b"x")).with_name("不存在.txt"))
        self.assertIn("不存在", self._rejected("--password-file", missing))
        for data in (b"", "\r\n第二行才是密码\n".encode("utf-8")):
            self.assertIn("为空", self._rejected("--password-file",
                                               self._password_file(data)))

    def test_non_utf8_password_file_is_rejected(self):
        pw_file = self._password_file("密码".encode("gbk"))
        self.assertIn("UTF-8", self._rejected("--password-file", pw_file))

    def test_quote_rejected_from_every_source(self):
        pw_file = self._password_file(b'a"b\n')
        self.assertIn("双引号", self._rejected("--password-file", pw_file))
        self.assertIn("双引号", self._rejected(env='a"b'))
        self.assertIn("双引号", self._rejected("--password", 'a"b'))

    def test_quote_in_overridden_source_is_ignored(self):
        """被盖过的来源根本不会交给 7z，里面的双引号不该拦住本轮。"""
        pw_file = self._password_file(b"clean\n")
        self.assertEqual("clean", self._effective_password(
            "--password", 'a"b', "--password-file", pw_file))

    def test_help_warns_that_password_flag_leaks(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            engine.main(["--help"])
        text = "".join(out.getvalue().split())  # argparse 按终端宽度折行，去掉空白再比
        for phrase in ("进程列表", "shell历史", "--password-file", "UNPACK_PASSWORD"):
            self.assertIn(phrase, text)

    def test_negative_limit_is_rejected(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            engine.main(["--limit", "-1"])
        self.assertIn("不能为负数", err.getvalue())

    def test_password_with_quote_is_rejected(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            engine.main(["--password", 'a"b', "--root", r"D:\somewhere"])
        self.assertIn("双引号", err.getvalue())


class LogCleanupTests(EngineTestBase):
    """S-7：日志文件名加随机后缀防同秒覆盖；初始化时清理旧日志只留最近 50 个。"""

    def test_old_logs_trimmed_to_keep_limit(self):
        log_dir = Path(engine.LOG_DIR)
        for i in range(55):
            (log_dir / f"run_20260101_0000{i:02d}.log").write_text("old", encoding="utf-8")
        logger = engine.RunLogger(NullReporter())
        names = {p.name for p in log_dir.glob("run_*.log")}
        self.assertLessEqual(len(names), engine.LOG_KEEP, "清理后不得超过保留上限")
        self.assertNotIn("run_20260101_000000.log", names, "最旧的日志应被清理")
        self.assertIn("run_20260101_000054.log", names, "最新的旧日志应保留")
        self.assertTrue(logger.path.is_file())

    def test_same_second_logs_do_not_collide(self):
        a = engine.RunLogger(NullReporter())
        b = engine.RunLogger(NullReporter())
        self.assertIsNotNone(a.path)
        self.assertIsNotNone(b.path)
        self.assertNotEqual(a.path, b.path, "同一秒创建的两个日志不能同名")


class ConflictMessageTests(EngineTestBase):
    """S-9：有历史记录但结果校验不一致时，冲突提示要追加警示；无历史时文案不变。"""

    def test_stale_history_noted_in_conflict_message(self):
        job = self.make_job()
        target = self.root / "内容"
        target.mkdir()
        (target / "old.txt").write_text("old", encoding="utf-8")
        key = engine.normcase(job.first_volume)
        # 历史记录的 summary 与现实树不符 → result_still_valid 为 False
        self.state[key] = {
            "version": engine.STATE_VERSION,
            "size": job.first_volume.stat().st_size,
            "target": str(target),
            "volumes": {key: engine._fingerprint(job.first_volume)},
            "summary": {"files": 99, "bytes": 1, "sha256": "0" * 64},
        }
        self.log.item_end = mock.Mock()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.assertEqual("skip", self.process(job))
        detail = self.log.item_end.call_args.args[2]
        self.assertIn("目标已存在同名文件夹", detail)
        self.assertIn("历史结果校验不一致，可能已被改动", detail)

    def test_fresh_conflict_has_no_stale_note(self):
        job = self.make_job()
        target = self.root / "内容"
        target.mkdir()
        (target / "old.txt").write_text("old", encoding="utf-8")
        self.log.item_end = mock.Mock()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.assertEqual("skip", self.process(job))
        detail = self.log.item_end.call_args.args[2]
        self.assertIn("目标已存在同名文件夹", detail)
        self.assertNotIn("历史结果校验不一致", detail)


class HashCacheTests(EngineTestBase):
    """E-1：指纹侧车缓存——跳过路径零读取，改动回落全量，删除路径必须全量。"""

    def _warm(self, job) -> dict:
        cache = engine.load_hashcache()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.assertEqual("ok", self.process(job, hashcache=cache))
        return cache

    def test_fast_path_skips_all_fingerprinting_on_skip(self):
        job = self.make_job()
        cache = self._warm(job)
        self.assertTrue(cache["entries"], "首轮解压应回填缓存")
        with mock.patch.object(engine, "run_7z") as run, \
                mock.patch.object(engine, "_fingerprint",
                                  side_effect=AssertionError("快路径不得读取任何文件内容")):
            status = self.process(job, hashcache=cache)
        self.assertEqual("skip", status)
        run.assert_not_called()  # 纯缓存跳过连 7z 都不需要
        self.assertTrue(job.first_volume.exists())

    def test_mtime_change_falls_back_to_full_verify(self):
        job = self.make_job()
        cache = self._warm(job)
        target_file = self.root / "内容" / "payload.txt"
        st = os.stat(target_file)
        os.utime(target_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        calls = []
        real_fp = engine._fingerprint

        def counting(path, **kwargs):
            calls.append(path)
            return real_fp(path, **kwargs)

        with mock.patch.object(engine, "run_7z") as run, \
                mock.patch.object(engine, "_fingerprint", side_effect=counting):
            status = self.process(job, hashcache=cache)
        self.assertEqual("skip", status)  # 内容没变，全量复验后仍命中
        self.assertTrue(calls, "mtime 变了必须回落全量哈希")
        self.assertIn(target_file, calls)
        run.assert_not_called()

    def test_delete_mode_always_full_hashes(self):
        job = self.make_job()
        cache = self._warm(job)
        calls = []
        real_fp = engine._fingerprint

        def counting(path, **kwargs):
            calls.append(path)
            return real_fp(path, **kwargs)

        with mock.patch.object(engine, "run_7z") as run, \
                mock.patch.object(engine, "_fingerprint", side_effect=counting):
            status = self.process(job, delete=True, hashcache=cache)
        self.assertEqual("ok", status)
        self.assertIn(job.first_volume, calls, "删除路径必须全量复核原包")
        self.assertIn(self.root / "内容" / "payload.txt", calls, "删除路径必须全量复核结果树")
        run.assert_not_called()  # 缓存命中直删不需要重新解压
        self.assertFalse(job.first_volume.exists())

    def test_round_counter_forces_full_reverify_and_refresh(self):
        job = self.make_job()
        with mock.patch.object(engine, "HASHCACHE_FULL_EVERY", 3), \
                mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            engine.run_scan([self.root], "pw", False, lambda: False, NullReporter())
            saved = engine.load_hashcache()
            self.assertEqual(1, saved["rounds"])
            self.assertTrue(saved["entries"])
            with mock.patch.object(engine, "_fingerprint",
                                   side_effect=AssertionError("未到期轮不得全量哈希")):
                engine.run_scan([self.root], "pw", False, lambda: False, NullReporter())
            calls = []
            real_fp = engine._fingerprint

            def counting(path, **kwargs):
                calls.append(path)
                return real_fp(path, **kwargs)

            with mock.patch.object(engine, "_fingerprint", side_effect=counting):
                engine.run_scan([self.root], "pw", False, lambda: False, NullReporter())
        self.assertTrue(calls, "到期轮必须强制全量复验")
        saved = engine.load_hashcache()
        self.assertEqual(0, saved["rounds"], "全量轮之后计数应清零")
        self.assertTrue(saved["entries"], "全量复验后缓存应刷新重建")

    def test_corrupt_cache_degrades_to_empty(self):
        Path(engine.HASHCACHE_FILE).write_text("{ 这不是合法 JSON", encoding="utf-8")
        cache = engine.load_hashcache()
        self.assertEqual({}, cache["entries"])
        self.assertEqual(0, cache["rounds"])

    def test_entries_are_capped_on_save(self):
        cache = engine.load_hashcache()
        for i in range(engine.HASHCACHE_KEEP + 10):
            # P2-2：条目必须是完整的身份五元组，否则会被当作旧版缓存丢弃。
            cache["entries"][f"p{i}"] = {"size": 1, "mtime_ns": i,
                                        "ctime_ns": i, "ino": i, "dev": 0,
                                        "sha256": "a" * 64}
        engine.save_hashcache(cache)
        saved = engine.load_hashcache()
        self.assertEqual(engine.HASHCACHE_KEEP, len(saved["entries"]))


class TargetsSidecarTests(EngineTestBase):
    """S-3a：瘦记录挤出的 target 落到 targets.txt，扫描时并入跳过集合。"""

    @staticmethod
    def _archived_entry(target: Path) -> dict:
        return {"version": engine.STATE_VERSION, "archived": True,
                "target": str(target), "volumes": {}, "summary": {}}

    def test_prune_reports_evicted_targets(self):
        state = {}
        for i in range(engine.ARCHIVED_KEEP + 5):
            state[rf"z:\offline\p{i}.rar"] = self._archived_entry(Path(rf"z:\offline\out{i}"))
        evicted = []
        self.assertTrue(engine.prune_state(state, evicted))
        self.assertEqual(5, len(evicted))
        self.assertEqual({rf"z:\offline\out{i}"
                          for i in range(engine.ARCHIVED_KEEP, engine.ARCHIVED_KEEP + 5)},
                         set(evicted))
        self.assertEqual(engine.ARCHIVED_KEEP, len(state))

    def test_evicted_targets_end_up_in_targets_file_and_are_skipped(self):
        # 统一用 resolve() 后的路径：scan_roots 会先 resolve 根目录，
        # mkdtemp 短路径（USERPR~1）与长路径不一致会让跳过集合对不上（见 v3.7.1）。
        base = self.root.resolve()
        deep = base / "深处"
        for i in range(engine.ARCHIVED_KEEP):
            (deep / f"包{i}").mkdir(parents=True)  # 只放空目录：不产生扫描任务
        evicted_dir = base / "旧结果"
        evicted_dir.mkdir()
        (evicted_dir / "nested.rar").write_bytes(b"x")
        os.utime(evicted_dir, (time.time() - 100000,) * 2)  # 目标最旧 → 被挤出
        entries = {engine.normcase(deep / f"包{i}" / f"p{i}.rar"):
                   self._archived_entry(deep / f"包{i}") for i in range(engine.ARCHIVED_KEEP)}
        entries[engine.normcase(base / "old.rar")] = self._archived_entry(evicted_dir)
        engine.STATE_FILE.write_text(json.dumps(entries, ensure_ascii=False),
                                     encoding="utf-8")
        (base / "loose.rar").write_bytes(b"x")
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                mock.patch.object(engine, "acquire_run_lock", return_value=None), \
                mock.patch.object(engine, "release_run_lock"), \
                mock.patch.object(engine, "find_7z", return_value="fake-7z"):
            result = engine.run_scan([self.root], "pw", False, lambda: False, NullReporter())
        self.assertTrue(Path(engine.TARGETS_FILE).is_file(), "挤出的 target 应写入 targets.txt")
        self.assertIn(str(evicted_dir),
                      Path(engine.TARGETS_FILE).read_text(encoding="utf-8"))
        self.assertEqual(1, result["ok"], f"只应处理 loose.rar（旧结果目录被跳过）: {result}")

    def test_corrupt_targets_file_degrades_with_warning(self):
        Path(engine.TARGETS_FILE).write_bytes(b"\xff\xfe\xff\x00 not utf8")
        extra, warn = engine.load_extra_targets()
        self.assertEqual([], extra)
        self.assertIn("无法读取", warn)
        # 降级为现有行为：run_scan 照常跑完
        (self.root / "loose.rar").write_bytes(b"x")
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                mock.patch.object(engine, "acquire_run_lock", return_value=None), \
                mock.patch.object(engine, "release_run_lock"), \
                mock.patch.object(engine, "find_7z", return_value="fake-7z"):
            result = engine.run_scan([self.root], "pw", False, lambda: False, NullReporter())
        self.assertEqual("finished", result["outcome"])


class ProbeFailureWarningTests(EngineTestBase):
    """#8（v4.1）：清单探测失败不能静默降级，必须留下告警；流程照常走完。"""

    def test_probe_failure_logs_warning_and_still_extracts(self):
        job = self.make_job()

        def no_listing(sevenzip, args, timeout=engine.SUBPROCESS_TIMEOUT, **kwargs):
            if args[0] == "l":
                return 1, "cannot open"
            return self.successful_7z(sevenzip, args, timeout)

        with mock.patch.object(engine, "run_7z", side_effect=no_listing), \
                mock.patch.object(self.log, "line", wraps=self.log.line) as line:
            self.assertEqual("ok", self.process(job))
        warns = [c.args[0] for c in line.call_args_list
                 if len(c.args) > 1 and c.args[1] == "warn"]
        self.assertTrue(any("清单" in w and "预检" in w for w in warns),
                        f"探测失败必须告警: {warns}")
        self.assertTrue((self.root / "内容" / "payload.txt").is_file())

    def test_probe_ok_has_no_warning(self):
        job = self.make_job()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                mock.patch.object(self.log, "line", wraps=self.log.line) as line:
            self.assertEqual("ok", self.process(job))
        warns = [c.args[0] for c in line.call_args_list
                 if len(c.args) > 1 and c.args[1] == "warn"]
        self.assertFalse(any("无法读取包内清单" in w for w in warns))


class ItemMetaTests(EngineTestBase):
    """v4.1：item_end 元数据——真失败/partial 可重试，良性跳过不可重试。"""

    def _meta(self, job, **kw):
        self.log.item_end = mock.Mock()
        status = self.process(job, **kw)
        return status, self.log.item_end.call_args.kwargs["meta"]

    def test_wrong_password_is_retriable(self):
        job = self.make_job()

        def bad_password(sevenzip, args, timeout=engine.SUBPROCESS_TIMEOUT, **kwargs):
            if args[0] == "t":
                return 2, "Wrong password"
            return self.successful_7z(sevenzip, args, timeout)

        with mock.patch.object(engine, "run_7z", side_effect=bad_password):
            status, meta = self._meta(job)
        self.assertEqual("skip", status)
        self.assertTrue(meta["retriable"])
        self.assertEqual(str(job.first_volume), meta["archive"])

    def test_cached_skip_is_benign(self):
        job = self.make_job()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.process(job)
        status, meta = self._meta(job)
        self.assertEqual("skip", status)
        self.assertFalse(meta["retriable"])
        self.assertEqual(str(self.root / "内容"), meta["target"])

    def test_conflict_skip_is_retriable(self):
        job = self.make_job()
        (self.root / "内容").mkdir()
        (self.root / "内容" / "old.txt").write_text("old", encoding="utf-8")
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            status, meta = self._meta(job)
        self.assertEqual("skip", status)
        self.assertTrue(meta["retriable"])

    def test_partial_delete_is_retriable(self):
        job = self.make_job(split=True)
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                self.occupied({"sample.part2.rar"}), \
                mock.patch.object(engine.time, "sleep"):
            status, meta = self._meta(job, delete=True)
        self.assertEqual("partial", status)
        self.assertTrue(meta["retriable"])

    def test_user_stop_is_benign(self):
        job = self.make_job()
        status, meta = self._meta(job, stop=lambda: True)
        self.assertEqual("skip", status)
        self.assertFalse(meta["retriable"])

    def test_fresh_success_carries_target_and_not_retriable(self):
        job = self.make_job()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            status, meta = self._meta(job)
        self.assertEqual("ok", status)
        self.assertFalse(meta["retriable"])
        self.assertEqual(str(self.root / "内容"), meta["target"])

    def test_empty_archive_skip_is_benign(self):
        job = self.make_job()

        def only_dirs(sevenzip, args, timeout=engine.SUBPROCESS_TIMEOUT, **kwargs):
            if args[0] == "t":
                return 0, "Everything is Ok"
            if args[0] == "l":
                return 0, "----------\nPath = 只有空目录\nAttributes = D\n"
            out = Path(next(a[2:] for a in args if a.startswith("-o")))
            (out / "只有空目录").mkdir(parents=True)
            return 0, "Everything is Ok"

        with mock.patch.object(engine, "run_7z", side_effect=only_dirs):
            status, meta = self._meta(job)
        self.assertEqual("skip", status)
        self.assertFalse(meta["retriable"])


class OnlyPathsTests(EngineTestBase):
    """v4.1：重试通道按首卷完整路径精确过滤，绝不用子串。"""

    def _run(self, only_paths):
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                mock.patch.object(engine, "acquire_run_lock", return_value=None), \
                mock.patch.object(engine, "release_run_lock"), \
                mock.patch.object(engine, "find_7z", return_value="fake-7z"):
            return engine.run_scan([self.root], "pw", False, lambda: False,
                                   NullReporter(), only_paths=only_paths)

    def test_exact_path_filter_not_substring(self):
        (self.root / "sample.rar").write_bytes(b"a")
        (self.root / "sample2.rar").write_bytes(b"b")
        result = self._run([str(self.root / "sample.rar")])
        self.assertEqual(1, result["ok"], result)
        self.assertTrue((self.root / "内容").is_dir())
        # sample2 未被处理：它没有产生任何结果目录，原包仍在
        self.assertTrue((self.root / "sample2.rar").exists())
        self.assertEqual({"sample2.rar"},
                         {p.name for p in self.root.iterdir()
                          if p.suffix == ".rar"} - {"sample.rar"})

    def test_missing_target_warns(self):
        (self.root / "sample.rar").write_bytes(b"a")
        reporter = mock.Mock(spec=engine.Reporter)
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                mock.patch.object(engine, "acquire_run_lock", return_value=None), \
                mock.patch.object(engine, "release_run_lock"), \
                mock.patch.object(engine, "find_7z", return_value="fake-7z"):
            engine.run_scan([self.root], "pw", False, lambda: False, reporter,
                            only_paths=[str(self.root / "不存在.rar")])
        warns = [c.args[0] for c in reporter.line.call_args_list
                 if len(c.args) > 1 and c.args[1] == "warn"]
        self.assertTrue(any("重试目标未在本轮扫描中出现" in w for w in warns))


class RebindTests(EngineTestBase):
    """v4.1 #2：结果搬家后按同名 + 整树摘要重新绑定 target。"""

    def _establish(self):
        """解压一个任务并返回 (job, state条目)。"""
        job = self.make_job()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.assertEqual("ok", self.process(job))
        return job, self.state[engine.normcase(job.first_volume)]

    def test_candidate_found_after_move(self):
        job, entry = self._establish()
        new_home = self.root / "新位置"
        new_home.mkdir()
        shutil.move(str(self.root / "内容"), str(new_home / "内容"))
        cands = engine.scan_rebind_candidates(self.state, new_home)
        self.assertEqual(1, len(cands))
        self.assertEqual(str(new_home / "内容"), cands[0]["new_target"])
        self.assertEqual(engine.normcase(job.first_volume), cands[0]["key"])

    def test_same_name_different_content_rejected(self):
        job, entry = self._establish()
        shutil.rmtree(self.root / "内容")
        impostor = self.root / "别处" / "内容"
        impostor.mkdir(parents=True)
        (impostor / "payload.txt").write_bytes(b"evil")
        self.assertEqual([], engine.scan_rebind_candidates(self.state, self.root / "别处"))

    def test_target_still_present_is_skipped(self):
        self._establish()
        self.assertEqual([], engine.scan_rebind_candidates(self.state, self.root))

    def test_archived_entry_is_skipped(self):
        job, entry = self._establish()
        shutil.rmtree(self.root / "内容")
        entry["archived"] = True
        entry["summary"] = {}
        moved = self.root / "新位置" / "内容"
        moved.mkdir(parents=True)
        (moved / "payload.txt").write_bytes(b"data")
        self.assertEqual([], engine.scan_rebind_candidates(self.state, self.root))

    def test_depth_limit(self):
        job, entry = self._establish()
        deep = self.root / "l1" / "l2" / "l3" / "l4"
        deep.mkdir(parents=True)
        shutil.move(str(self.root / "内容"), str(deep / "内容"))
        self.assertEqual([], engine.scan_rebind_candidates(self.state, self.root))
        cands = engine.scan_rebind_candidates(self.state, self.root, max_depth=6)
        self.assertEqual(1, len(cands))

    def test_apply_then_cache_hit_without_7z(self):
        job, entry = self._establish()
        new_home = self.root / "新位置"
        new_home.mkdir()
        shutil.move(str(self.root / "内容"), str(new_home / "内容"))
        cands = engine.scan_rebind_candidates(self.state, new_home)
        self.assertEqual(1, engine.apply_rebind(self.state, cands, self.log))
        self.assertEqual(str(new_home / "内容"), entry["target"])
        with mock.patch.object(engine, "run_7z") as run:
            self.assertEqual("skip", self.process(job))
            run.assert_not_called()
        self.assertTrue(job.first_volume.exists())

    def test_apply_save_failure_reports_zero(self):
        job, entry = self._establish()
        old_target = entry["target"]
        moves = [{"key": engine.normcase(job.first_volume),
                  "new_target": str(self.root / "新位置")}]
        with mock.patch.object(engine, "save_state", side_effect=OSError("denied")), \
                mock.patch.object(self.log, "line", wraps=self.log.line) as line:
            self.assertEqual(0, engine.apply_rebind(self.state, moves, self.log))
        warns = [c.args[0] for c in line.call_args_list
                 if len(c.args) > 1 and c.args[1] == "warn"]
        self.assertTrue(any("重绑定保存失败" in w for w in warns))

    def test_stop_check_halts_scan(self):
        job, entry = self._establish()
        new_home = self.root / "新位置"
        new_home.mkdir()
        shutil.move(str(self.root / "内容"), str(new_home / "内容"))
        self.assertEqual([], engine.scan_rebind_candidates(
            self.state, new_home, stop_check=lambda: True))


class SmallFixTests(EngineTestBase):
    """v4.2 小修：摘要排序 tie-break / 缓存命中触碰 / 清单阶段响应停止。"""

    def test_summary_sort_is_case_tie_broken(self):
        d = self.root / "树"
        d.mkdir()
        (d / "A.txt").write_bytes(b"a")
        (d / "a.txt").write_bytes(b"b")  # 仅大小写不同（NTFS 默认不敏感则跳过）
        if not (d / "A.txt").exists() or not (d / "a.txt").exists():
            self.skipTest("文件系统大小写不敏感")
        s1 = engine.tree_summary(d)
        s2 = engine.tree_summary(d)
        self.assertEqual(s1, s2)

    def test_fast_hit_touches_entry_to_end(self):
        cache = engine.load_hashcache()
        cache["entries"]["old"] = {"size": 1, "mtime_ns": 1, "ctime_ns": 1,
                                   "ino": 1, "dev": 0, "sha256": "a" * 64}
        job = self.make_job()
        key = engine.normcase(job.first_volume)
        ident = engine._stat_identity(job.first_volume)
        cache["entries"][key] = {**ident, "sha256": "b" * 64}
        engine.snapshot_files([job.first_volume], cache=cache, fast=True)
        self.assertEqual(key, list(cache["entries"])[-1],
                         "命中的条目应被移动到末尾（近似 LRU）")

    def test_probe_receives_stop_check(self):
        job = self.make_job()
        seen = {}

        def spy(sevenzip, args, timeout=engine.SUBPROCESS_TIMEOUT, **kwargs):
            if args[0] == "l":
                seen["stop_check"] = kwargs.get("stop_check")
            return self.successful_7z(sevenzip, args, timeout)

        stop = lambda: False
        with mock.patch.object(engine, "run_7z", side_effect=spy):
            self.process(job, stop=stop)
        self.assertIs(seen["stop_check"], stop, "清单阶段必须透传 stop_check")


class BundledRuntimeTests(unittest.TestCase):
    """v5.0：exe 版的运行目录与自带 7-Zip 释放（发布形态的核心语义）。"""

    def test_source_mode_keeps_data_next_to_code(self):
        """源码运行必须保持「文件旁边」，否则既有测试的 mock 全要跟着改。"""
        self.assertFalse(engine._is_frozen())
        self.assertEqual(Path(engine.__file__).resolve().parent, engine._data_dir())

    def test_frozen_mode_uses_localappdata(self):
        """frozen 时必须落在 %LOCALAPPDATA%\\批量解压助手，绝不写回临时解压目录。"""
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(engine, "_is_frozen", return_value=True), \
                    mock.patch.dict(os.environ, {"LOCALAPPDATA": tmp}):
                d = engine._data_dir()
            self.assertEqual(Path(tmp) / engine.APP_NAME, d)
            self.assertTrue(d.is_dir(), "首次运行应自动建好运行目录")

    def test_frozen_without_localappdata_falls_back_home(self):
        env = {"APPDATA": os.environ.get("APPDATA", str(Path.home()))}
        with mock.patch.object(engine, "_is_frozen", return_value=True), \
                mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("LOCALAPPDATA", None)
            with tempfile.TemporaryDirectory() as tmp:
                os.environ["APPDATA"] = tmp
                self.assertEqual(Path(tmp) / engine.APP_NAME, engine._data_dir())

    def test_ensure_bundled_7z_is_noop_in_source_mode(self):
        """源码运行没有 _MEIPASS，不该凭空写出 bin\\7z-*。"""
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(engine, "APP_DIR", Path(tmp)), \
                    mock.patch.object(engine, "_meipass_dir", return_value=None):
                self.assertEqual("", engine.ensure_bundled_7z())
            self.assertFalse((Path(tmp) / "bin").exists())

    def test_ensure_bundled_7z_releases_all_files_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "mei"
            src.mkdir()
            for name in engine.BUNDLED_FILES:
                (src / name).write_bytes(b"payload-" + name.encode())
            app = Path(tmp) / "app"
            with mock.patch.object(engine, "APP_DIR", app), \
                    mock.patch.object(engine, "_meipass_dir", return_value=src):
                got = engine.ensure_bundled_7z()
                target = app / "bin" / f"7z-{engine.BUNDLED_7Z_VERSION}"
                self.assertEqual(str(target / "7z.exe"), got)
                for name in engine.BUNDLED_FILES:
                    self.assertTrue((target / name).is_file())
                # 第二次调用不重复复制（已完整时直接返回）
                (src / "7z.exe").write_bytes(b"changed")
                self.assertEqual(str(target / "7z.exe"), engine.ensure_bundled_7z())
                self.assertEqual(b"payload-7z.exe", (target / "7z.exe").read_bytes())

    def test_bundled_7z_ranks_before_system_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "app"
            target = app / "bin" / f"7z-{engine.BUNDLED_7Z_VERSION}"
            target.mkdir(parents=True)
            (target / "7z.exe").write_bytes(b"x")
            (target / "7z.dll").write_bytes(b"x")
            with mock.patch.object(engine, "APP_DIR", app), \
                    mock.patch.object(engine, "SEVENZIP_CANDIDATES",
                                      (str(Path(tmp) / "sys" / "7z.exe"),)):
                self.assertEqual(str(target / "7z.exe"), engine.find_7z(), "自带优先")

    def test_bundled_7z_without_dll_is_ignored(self):
        """只有 7z.exe 没有 7z.dll 是坏状态：RAR 解码器在 dll 里，必须当不存在。"""
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "app"
            target = app / "bin" / f"7z-{engine.BUNDLED_7Z_VERSION}"
            target.mkdir(parents=True)
            (target / "7z.exe").write_bytes(b"x")
            with mock.patch.object(engine, "APP_DIR", app):
                self.assertEqual("", engine._bundled_7z_path())


class Find7zTests(unittest.TestCase):
    """v4.2：自定义路径优先且无效不静默回落；注册表作为第三候选。"""

    def test_custom_path_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "7z.exe"
            fake.write_bytes(b"x")
            self.assertEqual(str(fake), engine.find_7z(str(fake)))

    def test_invalid_custom_returns_empty_not_fallback(self):
        self.assertEqual("", engine.find_7z(r"Z:\不存在\7z.exe"))

    def test_registry_candidate_used_when_fixed_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_dir = Path(tmp)
            (fake_dir / "7z.exe").write_bytes(b"x")
            # v5.0：自带 7-Zip 排在注册表之前；这条测的是「固定路径都没有」时的回落，
            # 因此显式关掉自带候选，否则本机 bin\7z-* 会先命中。
            with mock.patch.object(engine, "SEVENZIP_CANDIDATES", ()), \
                    mock.patch.object(engine, "_bundled_7z_path", return_value=""), \
                    mock.patch.object(engine, "_sevenzip_registry_path",
                                      return_value=str(fake_dir / "7z.exe")):
                self.assertEqual(str(fake_dir / "7z.exe"), engine.find_7z())

    def test_run_scan_bad_custom_path_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reporter = mock.Mock(spec=engine.Reporter)
            with mock.patch.object(engine, "LOG_DIR", root / "logs"):
                result = engine.run_scan([root], "pw", False, lambda: False,
                                         reporter, sevenzip_path=r"Z:\无\7z.exe")
            self.assertEqual("failed", result["outcome"])
            errs = [c.args[0] for c in reporter.line.call_args_list
                    if len(c.args) > 1 and c.args[1] == "err"]
            self.assertTrue(any("自定义 7z 路径" in e for e in errs))


class ExtraFormatTests(EngineTestBase):
    """v4.2 格式扩展：默认关闭行为不变；打开后 zip/7z/001/z01 走同一套闸门。"""

    def test_default_off_keeps_notices(self):
        (self.root / "a.zip").write_bytes(b"x")
        (self.root / "b.7z").write_bytes(b"x")
        (self.root / "c.001").write_bytes(b"x")
        jobs, notices = engine.scan_roots([self.root], set())
        self.assertFalse(jobs)
        self.assertTrue(any("扩展格式" in n for n in notices))

    def test_extra_single_zip_and_7z(self):
        (self.root / "a.zip").write_bytes(b"x")
        (self.root / "b.7z").write_bytes(b"x")
        jobs, _ = engine.scan_roots([self.root], set(), extra_formats=True)
        self.assertEqual({"a", "b"}, {j.base for j in jobs})
        for j in jobs:
            self.assertEqual("extra_single", j.kind)
            self.assertEqual(engine.normcase(self.root.resolve()),
                             engine.normcase(j.result_parent.resolve()))

    def test_numeric_split_grouping_and_collection(self):
        box = self.root / "71000"
        box.mkdir()
        for i in (1, 2, 3):
            (box / f"set.7z.{i:03d}").write_bytes(b"v")
        jobs, _ = engine.scan_roots([self.root], set(), extra_formats=True)
        self.assertEqual(1, len(jobs))
        j = jobs[0]
        self.assertEqual("split_num", j.kind)
        self.assertEqual("set.7z", j.base)
        self.assertEqual("set.7z.001", j.first_volume.name)
        names = {p.name for p in engine.collect_volume_files(j)}
        self.assertEqual({"set.7z.001", "set.7z.002", "set.7z.003"}, names)

    def test_orphan_numeric_continuation_not_grouped(self):
        (self.root / "data.002").write_bytes(b"x")
        (self.root / "data.003").write_bytes(b"x")
        jobs, _ = engine.scan_roots([self.root], set(), extra_formats=True)
        self.assertFalse(jobs, "没有 .001 的孤立数字后缀文件不能被当成压缩包")

    def test_zip_split_prefers_main_zip(self):
        box = self.root / "71001"
        box.mkdir()
        (box / "pack.zip").write_bytes(b"v")
        (box / "pack.z01").write_bytes(b"v")
        (box / "pack.z02").write_bytes(b"v")
        jobs, _ = engine.scan_roots([self.root], set(), extra_formats=True)
        self.assertEqual(1, len(jobs))
        j = jobs[0]
        self.assertEqual("split_zip", j.kind)
        self.assertEqual("pack.zip", j.first_volume.name)
        self.assertEqual({"pack.zip", "pack.z01", "pack.z02"},
                         {p.name for p in engine.collect_volume_files(j)})

    def test_extra_single_extract_and_delete(self):
        (self.root / "solo.zip").write_bytes(b"archive")
        jobs, _ = engine.scan_roots([self.root], set(), extra_formats=True)
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.assertEqual("ok", self.process(jobs[0], delete=True))
        self.assertFalse((self.root / "solo.zip").exists())
        self.assertTrue((self.root / "内容" / "payload.txt").is_file())

    def test_run_scan_passes_extra_formats(self):
        (self.root / "solo.7z").write_bytes(b"archive")
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                mock.patch.object(engine, "acquire_run_lock", return_value=None), \
                mock.patch.object(engine, "release_run_lock"), \
                mock.patch.object(engine, "find_7z", return_value="fake-7z"):
            result = engine.run_scan([self.root], "pw", False, lambda: False,
                                     NullReporter(), extra_formats=True)
        self.assertEqual(1, result["ok"], result)


class ConflictRenameTests(EngineTestBase):
    """v4.2 冲突自动改名：默认关闭；打开后全新冲突改名解压，历史目标绝不改名。"""

    def _run(self, job, **kw):
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            return engine.process_job(job, "pw", kw.pop("delete", False),
                                      lambda: False, self.log, "fake",
                                      self.state, **kw)

    def test_default_off_still_skips(self):
        job = self.make_job()
        (self.root / "内容").mkdir()
        self.assertEqual("skip", self._run(job))

    def test_fresh_conflict_renames_and_extracts(self):
        job = self.make_job()
        (self.root / "内容").mkdir()
        (self.root / "内容" / "old.txt").write_text("old", encoding="utf-8")
        self.assertEqual("ok", self._run(job, conflict_rename=True))
        self.assertTrue((self.root / "内容__2" / "payload.txt").is_file())
        self.assertEqual("old", (self.root / "内容" / "old.txt").read_text(encoding="utf-8"))

    def test_second_rename_increments(self):
        job = self.make_job()
        for name in ("内容", "内容__2"):
            (self.root / name).mkdir()
        self.assertEqual("ok", self._run(job, conflict_rename=True))
        self.assertTrue((self.root / "内容__3" / "payload.txt").is_file())

    def test_own_recorded_target_never_renamed(self):
        """重下/改动的包撞上自己的历史结果：即使开了改名也必须走冲突保护。"""
        job = self.make_job()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.process(job)
        job.first_volume.write_bytes(b"ARCHIVE")  # 同大小替换 → 历史失效
        self.assertEqual("skip", self._run(job, delete=True, conflict_rename=True))
        self.assertTrue(job.first_volume.exists())
        self.assertFalse((self.root / "内容__2").exists())

    def test_valid_history_still_skips_not_duplicates(self):
        job = self.make_job()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.process(job)
        self.assertEqual("skip", self._run(job, conflict_rename=True))
        self.assertFalse((self.root / "内容__2").exists())


class CrossCheckAndCompactTests(EngineTestBase):
    """v4.2：清单交叉核对仅告警；targets.txt 重复够多时压实。"""

    def test_cross_check_mismatch_warns_but_succeeds(self):
        job = self.make_job()

        def extra_file(sevenzip, args, timeout=engine.SUBPROCESS_TIMEOUT, **kwargs):
            if args[0] == "x":
                out = Path(next(a[2:] for a in args if a.startswith("-o")))
                (out / "内容").mkdir(parents=True)
                (out / "内容" / "payload.txt").write_bytes(b"data")
                (out / "内容" / "多余.bin").write_bytes(b"extra")  # 清单里没有
                return 0, "Everything is Ok"
            return self.successful_7z(sevenzip, args, timeout)

        with mock.patch.object(engine, "run_7z", side_effect=extra_file), \
                mock.patch.object(self.log, "line", wraps=self.log.line) as line:
            self.assertEqual("ok", self.process(job))
        warns = [c.args[0] for c in line.call_args_list
                 if len(c.args) > 1 and c.args[1] == "warn"]
        self.assertTrue(any("清单交叉核对不一致" in w for w in warns))

    def test_matching_extract_has_no_crosscheck_warning(self):
        job = self.make_job()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                mock.patch.object(self.log, "line", wraps=self.log.line) as line:
            self.assertEqual("ok", self.process(job))
        warns = [c.args[0] for c in line.call_args_list
                 if len(c.args) > 1 and c.args[1] == "warn"]
        self.assertFalse(any("清单交叉核对" in w for w in warns))

    def test_targets_compacted_when_duplicates_dominate(self):
        lines = [rf"D:\结果\{i % 60}" for i in range(300)]
        Path(engine.TARGETS_FILE).write_text("\n".join(lines) + "\n", encoding="utf-8")
        engine.compact_targets(self.log)
        after = Path(engine.TARGETS_FILE).read_text(encoding="utf-8").splitlines()
        self.assertEqual(60, len(after))
        self.assertEqual(60, len(set(after)))

    def test_targets_small_file_untouched(self):
        text = "D:\\a\nD:\\a\nD:\\b\n"
        Path(engine.TARGETS_FILE).write_text(text, encoding="utf-8")
        engine.compact_targets(self.log)
        self.assertEqual(text, Path(engine.TARGETS_FILE).read_text(encoding="utf-8"))


class VolumeSeriesPrecisionTests(EngineTestBase):
    """P0-1：分卷集合只认「从第 1 卷开始的连续链」，同基名普通文件绝不纳入删除。"""

    def test_contiguous_prefix_stops_at_gap(self):
        items = [(1, Path("a.001")), (2, Path("a.002")), (999, Path("a.999"))]
        got = engine._contiguous_prefix(items)
        self.assertEqual([1, 2], [n for n, _ in got])

    def test_numeric_split_gap_keeps_unrelated_file(self):
        box = self.root / "710"
        box.mkdir()
        for num in ("001", "002"):
            (box / f"pack.7z.{num}").write_bytes(b"vol")
        (box / "pack.7z.999").write_bytes(b"user-data")  # 普通文件，不是分卷
        jobs, notices = engine.scan_roots([self.root], set(), extra_formats=True)
        self.assertEqual(1, len(jobs))
        job = jobs[0]
        self.assertEqual("split_num", job.kind)
        self.assertEqual({"pack.7z.001", "pack.7z.002"},
                         {p.name for p in job.volumes},
                         "999 不连续，绝不纳入任务卷集合")
        self.assertTrue(any("不连续" in n for n in notices))

    def test_part_series_gap_keeps_unrelated_file(self):
        job = self.make_job(split=True)
        (job.parent / "sample.part999.rar").write_bytes(b"user-data")
        jobs, _ = engine.scan_roots([self.root], set())
        target = next(j for j in jobs if j.base == "sample")
        self.assertEqual({"sample.part1.rar", "sample.part2.rar"},
                         {p.name for p in target.volumes})

    def test_delete_mode_keeps_unrelated_numeric_file(self):
        box = self.root / "711"
        box.mkdir()
        for num in ("001", "002"):
            (box / f"pack.7z.{num}").write_bytes(b"vol")
        (box / "pack.7z.999").write_bytes(b"user-data")
        jobs, _ = engine.scan_roots([self.root], set(), extra_formats=True,
                                    output_dir=self.root)
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.assertEqual("ok", self.process(jobs[0], delete=True))
        self.assertFalse((box / "pack.7z.001").exists(), "真实卷应被删除")
        self.assertFalse((box / "pack.7z.002").exists())
        self.assertTrue((box / "pack.7z.999").exists(),
                        "不连续的同基名普通文件绝不能被删")

    def test_old_style_chain_gap_not_collected(self):
        job = engine.Job(self.root / "sample.rar", self.root, "sample",
                         "split_old", self.root, volumes=None)
        (self.root / "sample.rar").write_bytes(b"v")
        (self.root / "sample.r00").write_bytes(b"v")
        (self.root / "sample.r99").write_bytes(b"v")  # 中间有缺口
        chain = engine._series_chain(self.root, "sample", "split_old")
        names = {p.name for p in chain}
        self.assertIn("sample.r00", names)
        self.assertNotIn("sample.r99", names, "跳号的续卷不在连续链上")


class ReparsePointGuardTests(EngineTestBase):
    """P1-1：扫描/删除绝不穿过 Junction 或符号链接目录。"""

    def _make_junction(self, link: Path, target: Path) -> bool:
        if not hasattr(os, "name") or os.name != "nt":
            return False
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return created.returncode == 0 and link.exists()

    def test_scan_does_not_follow_junction(self):
        outside = self.root / "外部"
        outside.mkdir()
        (outside / "hidden.rar").write_bytes(b"x")
        scan = self.root / "扫描"
        scan.mkdir()
        (scan / "visible.rar").write_bytes(b"x")
        link = scan / "junction"
        if not self._make_junction(link, outside):
            self.skipTest("当前环境无法创建 Junction")
        jobs, _ = engine.scan_roots([scan], set())
        bases = {j.base for j in jobs}
        self.assertIn("visible", bases)
        self.assertNotIn("hidden", bases, "Junction 目标里的包不能被扫出来")

    def test_reparse_point_recognized(self):
        outside = self.root / "目标"
        outside.mkdir()
        link = self.root / "链接"
        if not self._make_junction(link, outside):
            self.skipTest("当前环境无法创建 Junction")
        self.assertTrue(engine._is_reparse_point(link),
                        "Junction 必须被识别为 reparse point")

    def test_safe_walk_skips_link_and_does_not_escape(self):
        outside = self.root / "界外"
        outside.mkdir()
        (outside / "secret.bin").write_bytes(b"x")
        tree = self.root / "结果"
        tree.mkdir()
        (tree / "ok.bin").write_bytes(b"x")
        link = tree / "junction"
        if not self._make_junction(link, outside):
            self.skipTest("当前环境无法创建 Junction")
        files = engine._safe_walk_files(tree)
        names = {p.name for p in files}
        self.assertIn("ok.bin", names)
        self.assertNotIn("secret.bin", names, "结果树枚举绝不能进入链接目标")

    def test_scan_does_not_follow_directory_symlink(self):
        outside = self.root / "符号目标"
        outside.mkdir()
        (outside / "linked.rar").write_bytes(b"x")
        scan = self.root / "扫描符号"
        scan.mkdir()
        link = scan / "dirlink"
        try:
            os.symlink(str(outside), str(link), target_is_directory=True)
        except (OSError, NotImplementedError, AttributeError):
            self.skipTest("当前环境无法创建目录符号链接")
        jobs, _ = engine.scan_roots([scan], set())
        self.assertNotIn("linked", {j.base for j in jobs},
                         "目录符号链接目标里的包不能被扫出来")
        self.assertTrue(engine._is_reparse_point(link))


class ReparseRootResultTests(EngineTestBase):
    """P1（复核）：结果根目录自身是 Junction/reparse point 时绝不能不逃逸。

    场景：历史结果目录被替换成指向外部目录的 Junction。若 _safe_walk_files 从
    root 内部开始遍历，就会穿过链接把外部文件算成「自己的结果」，删除模式下
    会误删原压缩包。这里验证整条校验链都拒绝这种 root。
    """

    def _make_junction(self, link: Path, target: Path) -> bool:
        if not hasattr(os, "name") or os.name != "nt":
            return False
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return created.returncode == 0 and link.exists()

    def _reparse_root(self) -> tuple[Path, Path] | None:
        outside = self.root / "outside"
        outside.mkdir()
        payload = b"secret-payload"
        (outside / "secret.bin").write_bytes(payload)
        target = self.root / "target"
        if not self._make_junction(target, outside):
            return None
        return target, outside

    def test_safe_walk_refuses_reparse_root(self):
        made = self._reparse_root()
        if made is None:
            self.skipTest("当前环境无法创建 Junction")
        target, _ = made
        self.assertTrue(engine._is_reparse_point(target))
        self.assertEqual([], engine._safe_walk_files(target),
                         "reparse root 必须拒绝遍历，不得返回外部文件")

    def test_tree_summary_refuses_reparse_root(self):
        made = self._reparse_root()
        if made is None:
            self.skipTest("当前环境无法创建 Junction")
        target, _ = made
        with self.assertRaises(RuntimeError):
            engine.tree_summary(target)
        self.assertIsNone(engine.tree_summary_cached(target, engine.load_hashcache()),
                          "快路径对 reparse root 必须返回 None")

    def test_tree_matches_false_for_reparse_target(self):
        made = self._reparse_root()
        if made is None:
            self.skipTest("当前环境无法创建 Junction")
        target, outside = made
        # 伪造与 outside 完全相同的历史摘要（若程序跟随链接就会误判为完整）
        engine.tree_summary  # noqa: B018  （仅说明：下面用真实外部树摘要构造）
        genuine = engine._digest_summary([
            ("secret.bin", (outside / "secret.bin").stat().st_size,
             engine._fingerprint(outside / "secret.bin")["sha256"])])
        prev = {"version": engine.STATE_VERSION, "target": str(target),
                "summary": genuine}
        self.assertFalse(engine.tree_matches(prev), "reparse target 必须判为不匹配")
        self.assertFalse(engine.result_still_valid(prev))

    def test_process_job_keeps_archive_when_result_root_is_junction(self):
        made = self._reparse_root()
        if made is None:
            self.skipTest("当前环境无法创建 Junction")
        target, outside = made
        job = self.make_job()
        genuine = engine._digest_summary([
            ("secret.bin", (outside / "secret.bin").stat().st_size,
             engine._fingerprint(outside / "secret.bin")["sha256"])])
        key = engine.normcase(job.first_volume)
        self.state[key] = {
            "version": engine.STATE_VERSION,
            "size": job.first_volume.stat().st_size,
            "target": str(target),
            "volumes": engine.snapshot_files([job.first_volume]),
            "summary": genuine,
        }
        # 劫持记录在复核阶段就必须被判为不可信（不能拿链接目标当自己的结果）。
        self.assertFalse(engine.result_still_valid(self.state[key]),
                         "reparse target 上的历史记录不得被判为可信")
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            status = self.process(job, delete=True)
        # 结果位置已被链接劫持 → 绝不把外部目录当可信结果直删原包。
        self.assertTrue(job.first_volume.exists(),
                        "结果不可信时必须保留原压缩包")
        self.assertEqual(b"secret-payload", (outside / "secret.bin").read_bytes(),
                         "外部目录内容不得被改动")
        self.assertEqual([], engine._safe_walk_files(target),
                         "_safe_walk_files 不得返回链接目标里的文件")
        self.assertIn(status, ("ok", "skip", "partial"))

    def test_scan_rebind_skips_reparse_search_root(self):
        made = self._reparse_root()
        if made is None:
            self.skipTest("当前环境无法创建 Junction")
        target, _ = made
        # 造一条 target 已不存在的记录，诱使候选扫描活动
        state = {engine.normcase(self.root / "gone.rar"): {
            "version": engine.STATE_VERSION,
            "target": str(self.root / "不存在的结果"),
            "summary": {"files": 1, "bytes": 6, "sha256": "a" * 64},
        }}
        self.assertEqual([], engine.scan_rebind_candidates(state, target),
                         "reparse search root 不得被当作候选来源")


class SameSizeSameMtimeTests(EngineTestBase):
    """P2-2：同 size、同 mtime、不同内容，安全结论必须是「重新全量校验」而非复用旧值。

    实测（本机 NTFS/Python3.12）：原地重写并回填 mtime 时 ctime/inode 都不变，
    只有同样大小+同样 mtime 的两个「不同 inode」才会被身份五元组区分开。
    因此安全边界只能落在「删除模式一律全量哈希」上：这里既验证快路径不会
    把 replace-by-rename 误判为完整，也验证删除模式确实逐字节重算。
    """

    def test_tree_summary_cached_rejects_swap_via_new_inode(self):
        tree = self.root / "结果"
        tree.mkdir()
        f = tree / "payload.bin"
        f.write_bytes(b"AAAA")
        cache = engine.load_hashcache()
        first = engine.tree_summary(tree, cache=cache)
        st = f.stat()
        # replace-by-rename（另一个 inode）+ 回填旧 mtime：ctime/inode 变了
        tmp = tree / "payload.tmp"
        tmp.write_bytes(b"BBBB")
        os.replace(tmp, f)
        os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
        quick = engine.tree_summary_cached(tree, cache)
        self.assertIsNone(quick, "换文件后快路径必须拒绝命中并回落全量哈希")
        again = engine.tree_summary(tree, cache=cache)
        self.assertNotEqual(first, again, "同大小不同内容的结果摘要必须不同")

    def test_delete_mode_always_full_hashes_even_same_size(self):
        job = self.make_job()
        cache = engine.load_hashcache()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.process(job, hashcache=cache)
        self.assertTrue(cache["entries"], "首轮应回填缓存")
        calls = []
        real_fp = engine._fingerprint

        def counting(path, **kwargs):
            calls.append(path)
            return real_fp(path, **kwargs)

        with mock.patch.object(engine, "_fingerprint", side_effect=counting), \
                mock.patch.object(engine, "run_7z", side_effect=self.successful_7z):
            self.assertEqual("ok", self.process(job, delete=True, hashcache=cache))
        self.assertIn(job.first_volume, calls,
                      "删除模式必须全量复核原包（不得靠 size+mtime 快路径放行）")
        self.assertFalse(job.first_volume.exists())


class BomStateTests(EngineTestBase):
    """P2-3：带 UTF-8 BOM 的合法 state.json 不能被误判为损坏。"""

    def test_bom_state_is_loaded_intact_and_not_backed_up(self):
        payload = json.dumps({"k": {"version": engine.STATE_VERSION}}, ensure_ascii=False)
        Path(engine.STATE_FILE).write_bytes(codecs.BOM_UTF8 + payload.encode("utf-8"))
        state = engine.load_state()
        self.assertEqual({"k": {"version": engine.STATE_VERSION}}, state)
        self.assertFalse(Path(engine.STATE_FILE).with_suffix(".bak").exists(),
                         "带 BOM 的合法状态不该被备份并清空")


class VolumesDivergedTests(EngineTestBase):
    """P2-5：外部修改的分卷不得继续自动删除，转明确人工处理状态。"""

    def test_partial_delete_then_volume_modified_goes_manual(self):
        job = self.make_job(split=True)
        (job.parent / "sample.part3.rar").write_bytes(b"third")
        # 第一次：part1 删掉，part2 删除失败 → partial，剩余 part2/part3。
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                self.occupied({"sample.part2.rar"}), \
                mock.patch.object(engine.time, "sleep"):
            self.assertEqual("partial", self.process(job, delete=True))
        key = engine.normcase(job.first_volume)
        self.assertTrue(self.state[key].get("pending_delete"))
        # part2（仍在本任务链上）被外部改动，且与 PK 同为 6 字节（同大小替换）。
        (job.parent / "sample.part2.rar").write_bytes(b"EVILPK")
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z) as run:
            status = self.process(job, delete=True)
        self.assertEqual("partial", status)
        self.assertTrue(self.state[key].get("manual_delete"),
                        "被外部改动的卷应转人工处理状态")
        self.assertFalse([c for c in run.call_args_list if c.args[1][0] == "x"],
                         "转人工处理后不得每轮重复解压")
        self.assertEqual(b"EVILPK", (job.parent / "sample.part2.rar").read_bytes(),
                         "被改动的卷绝不能被删除")
        # 后续轮次继续是 partial，不再重复解压（人工处理状态保持）。
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z) as run:
            self.assertEqual("partial", self.process(job, delete=True))
        self.assertFalse([c for c in run.call_args_list if c.args[1][0] == "x"])


class RealSplitVolumeDeleteTests(unittest.TestCase):
    """P0-1 真实 7-Zip 数字分卷 + 同基名普通文件：删除模式只删真实卷。"""

    def test_real_split_volumes_deleted_but_unrelated_999_kept(self):
        sevenzip = engine.find_7z()
        if not sevenzip:
            self.skipTest("本机没有可用的 7-Zip")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src" / "内容"
            src.mkdir(parents=True)
            (src / "payload.bin").write_bytes(b"x" * 6000)
            archive = root / "pack.7z"
            created = subprocess.run(
                [sevenzip, "a", "-t7z", "-mx=0", "-v1k", str(archive), str(src)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180)
            self.assertEqual(0, created.returncode,
                             created.stdout.decode("utf-8", "replace"))
            shutil.rmtree(root / "src")
            vols = sorted(p.name for p in root.glob("pack.7z.*"))
            self.assertGreaterEqual(len(vols), 2, f"应生成多个分卷: {vols}")
            # 普通用户文件：同基名、不连续的数字后缀
            unrelated = root / "pack.7z.999"
            payload = "用户自己的文件，不是分卷".encode("utf-8")
            unrelated.write_bytes(payload)
            with mock.patch.object(engine, "STATE_FILE", root / "state.json"), \
                    mock.patch.object(engine, "LOG_DIR", root / "logs"), \
                    mock.patch.object(engine, "HASHCACHE_FILE",
                                      root / "hashcache.json"), \
                    mock.patch.object(engine, "TARGETS_FILE", root / "targets.txt"):
                result = engine.run_scan([root], "", True, lambda: False,
                                         NullReporter(), extra_formats=True)
            self.assertEqual(1, result["ok"], result)
            self.assertTrue((root / "内容" / "payload.bin").is_file(),
                            "真实分卷应被正常解压")
            for name in vols:
                self.assertFalse((root / name).exists(), f"真实卷应被删除: {name}")
            self.assertTrue(unrelated.exists(),
                            "不连续的同基名普通文件绝不能被删除")
            self.assertEqual(payload, unrelated.read_bytes())


class LauncherImportFailureTests(unittest.TestCase):
    """P3-4：launcher 在 main() try 内导入 engine；导入失败也必须写 crash.log。

    进程内加载临时目录里的 launcher.py（弹窗用 mock 顶掉，避免测试被模态框挂住）。
    """

    def test_import_failure_writes_crash_log_and_exits_nonzero(self):
        src = PROJECT_ROOT
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copyfile(src / "launcher.py", root / "launcher.py")
            (root / "engine.py").write_text(
                "raise RuntimeError('boom-import')\n", encoding="utf-8")
            (root / "ui_theme.py").write_text("x = 1\n", encoding="utf-8")
            spec = importlib.util.spec_from_file_location(
                "launcher_under_test", root / "launcher.py")
            mod = importlib.util.module_from_spec(spec)
            saved_path = list(sys.path)
            saved_engine = sys.modules.pop("engine", None)
            sys.path.insert(0, str(root))  # 让临时目录里的坏 engine.py 优先
            try:
                spec.loader.exec_module(mod)
                with mock.patch.object(mod, "_show_error") as show:
                    code = mod.main()
            finally:
                if saved_engine is not None:
                    sys.modules["engine"] = saved_engine
                    sys.modules.pop("launcher_under_test", None)
                sys.path[:] = saved_path
            self.assertEqual(1, code, "导入失败必须返回非零退出码")
            show.assert_called_once()
            crash = root / "crash.log"
            self.assertTrue(crash.is_file(), "导入失败也必须留下 crash.log")
            self.assertIn("boom-import", crash.read_text(encoding="utf-8"))


class CliExitCodeTests(unittest.TestCase):
    """P2-6：启动失败必须返回非零退出码。"""

    def _run(self, args, cwd):
        return subprocess.run(
            [sys.executable, str(Path(cwd) / "engine.py"), *args],
            cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=120)

    def test_bad_sevenzip_path_exits_nonzero(self):
        src_dir = PROJECT_ROOT
        with tempfile.TemporaryDirectory() as tmp:
            # 拷一份 engine.py 到临时目录跑，绝不碰真实工作区。
            shutil.copyfile(src_dir / "engine.py", Path(tmp) / "engine.py")
            proc = self._run(["--sevenzip", r"Z:\无\7z.exe", "--root", tmp], tmp)
        self.assertEqual(2, proc.returncode,
                         proc.stdout.decode("utf-8", "replace")[-400:])

    def test_negative_limit_still_argparse_error(self):
        src_dir = PROJECT_ROOT
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copyfile(src_dir / "engine.py", Path(tmp) / "engine.py")
            proc = self._run(["--limit", "-1", "--root", tmp], tmp)
        self.assertEqual(2, proc.returncode, "argparse 参数错误仍以 2 退出")


class DryRunNoSideEffectTests(EngineTestBase):
    """P3-5：dry_run 不得修改 state/cache/log。"""

    def test_dry_run_writes_nothing(self):
        (self.root / "sample.rar").write_bytes(b"x")
        log_before = set(Path(engine.LOG_DIR).glob("run_*.log"))
        state_before = Path(engine.STATE_FILE).read_bytes() \
            if Path(engine.STATE_FILE).exists() else None
        with mock.patch.object(engine, "acquire_run_lock") as lock, \
                mock.patch.object(engine, "run_7z") as run:
            result = engine.run_scan([self.root], "pw", False, lambda: False,
                                     NullReporter(), dry_run=True)
        self.assertEqual("finished", result["outcome"])
        lock.assert_not_called()
        run.assert_not_called()
        state_after = Path(engine.STATE_FILE).read_bytes() \
            if Path(engine.STATE_FILE).exists() else None
        self.assertEqual(state_before, state_after, "dry_run 不得改 state")
        self.assertFalse(Path(engine.HASHCACHE_FILE).exists(),
                         "dry_run 不得写指纹缓存")
        log_after = set(Path(engine.LOG_DIR).glob("run_*.log"))
        self.assertEqual(log_before, log_after, "dry_run 不得新落日志")


class HandleDeleteTests(EngineTestBase):
    """P2-7：句柄级删除——校验与删除作用于同一文件对象，消除 TOCTOU 窗口。

    Windows 上默认走该路径；非 Windows 或无权限时回退普通路径，并保留极短
    残余窗口（此处也验证回退路径行为正确，不静默降级）。
    """

    def _real(self, root: Path, name: str, data: bytes) -> Path:
        p = root / name
        p.write_bytes(data)
        return p

    def test_handle_delete_removes_verified_file(self):
        if not engine._can_use_win32_delete():
            self.skipTest("非 Windows，句柄级删除不可用")
        with tempfile.TemporaryDirectory() as tmp:
            p = self._real(Path(tmp), "v.bin", b"payload-123")
            want = engine._fingerprint(p)
            self.assertEqual("deleted", engine._delete_verified_handle(p, want))
            self.assertFalse(p.exists())

    def test_handle_delete_refuses_changed_content(self):
        if not engine._can_use_win32_delete():
            self.skipTest("非 Windows，句柄级删除不可用")
        with tempfile.TemporaryDirectory() as tmp:
            p = self._real(Path(tmp), "v.bin", b"payload-123")
            want = engine._fingerprint(p)
            p.write_bytes(b"PAYLOAD-999")  # 同长度不同内容
            self.assertEqual("changed", engine._delete_verified_handle(p, want))
            self.assertTrue(p.exists(), "内容不符必须拒绝删除")

    def test_handle_open_blocks_concurrent_writers(self):
        """句柄存活期间，另一个写句柄必须拿不到写权限（这正是消除窗口的机制）。"""
        if not engine._can_use_win32_delete():
            self.skipTest("非 Windows，句柄级删除不可用")
        with tempfile.TemporaryDirectory() as tmp:
            p = self._real(Path(tmp), "v.bin", b"payload-123")
            handle = engine._win32_open_for_delete(p)
            try:
                with self.assertRaises(OSError):
                    with open(p, "r+b") as fh:  # 共享冲突 → PermissionError(OSError)
                        fh.write(b"X")
            finally:
                engine._win32_close_handle(handle)
            self.assertEqual(b"payload-123", p.read_bytes(),
                             "句柄存活期间内容不得被改写")

    def test_fallback_when_handle_unavailable_still_deletes(self):
        """没有句柄能力时，明确回退到「哈希+unlink」，删除仍然成功。"""
        job = self.make_job()
        with mock.patch.object(engine, "run_7z", side_effect=self.successful_7z), \
                mock.patch.object(engine, "_can_use_win32_delete", return_value=False):
            self.assertEqual("ok", self.process(job, delete=True))
        self.assertFalse(job.first_volume.exists(), "回退路径也应删掉已验证的原包")

    def test_handle_failure_falls_back_without_losing_safety(self):
        """句柄路径抛不可用 → 回退普通路径；内容仍须复核后才删。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = self._real(Path(tmp), "v.bin", b"abc")
            want = engine._fingerprint(p)
            with mock.patch.object(engine, "_win32_open_for_delete",
                                   side_effect=engine._Win32DeleteUnavailable("no")):
                job = engine.Job(p, Path(tmp), "v", "single", Path(tmp), volumes=[p])
                ok, fail, errs, changed = engine._delete_volumes(
                    job, [p], {engine.normcase(p): want})
            self.assertEqual((1, 0), (ok, fail), errs)
            self.assertFalse(p.exists())


class Active7zRegistryTests(unittest.TestCase):
    """强制关窗时只结束本程序自己启动的 7z，绝不按映像名批量杀。"""

    def setUp(self):
        engine._ACTIVE_7Z.clear()
        self.addCleanup(engine._ACTIVE_7Z.clear)

    def _proc(self, pid: int):
        proc = mock.Mock()
        proc.pid = pid
        return proc

    def test_kill_only_touches_registered_pids(self):
        proc = self._proc(4242)
        engine._register_7z(proc, "x -y")
        with mock.patch.object(engine.subprocess, "run") as run:
            killed = engine.kill_active_7z()
        self.assertEqual(["4242（x -y）"], killed)
        args = run.call_args.args[0]
        self.assertEqual(["taskkill", "/T", "/F", "/PID", "4242"], args)
        self.assertNotIn("/IM", args, "绝不能按映像名杀，会误伤用户其他 7z")
        proc.kill.assert_called_once()

    def test_unregistered_proc_is_left_alone(self):
        engine._register_7z(self._proc(1), "a")
        engine._unregister_7z(self._proc(1))
        with mock.patch.object(engine.subprocess, "run") as run:
            self.assertEqual([], engine.kill_active_7z())
        run.assert_not_called()

    def test_taskkill_failure_still_tries_kill_and_never_raises(self):
        proc = self._proc(7)
        engine._register_7z(proc, "")
        with mock.patch.object(engine.subprocess, "run",
                               side_effect=OSError("no taskkill")):
            self.assertEqual(["7"], engine.kill_active_7z())
        proc.kill.assert_called_once()

    def test_kill_failure_is_swallowed(self):
        """连 proc.kill() 都失败时也不能抛：窗口该关还是要关。"""
        proc = self._proc(8)
        proc.kill.side_effect = OSError("already gone")
        engine._register_7z(proc, "t")
        with mock.patch.object(engine.subprocess, "run",
                               side_effect=OSError("no taskkill")):
            self.assertEqual(["8（t）"], engine.kill_active_7z())

    def test_proc_without_pid_is_skipped_not_fatal(self):
        """登记只是记账：拿不到 pid 的 proc 不能把 run_7z 带崩。"""
        class NoPid:
            def __init__(self):
                self.stdout = _FakeStdout([b"Everything is Ok\r\n"])

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

        with mock.patch.object(engine.subprocess, "Popen", return_value=NoPid()):
            rc, out = engine.run_7z("7z", ["t", "x.7z"], on_progress=lambda pct: None)
        self.assertEqual(0, rc)
        self.assertIn("Everything is Ok", out)
        self.assertEqual({}, engine._ACTIVE_7Z)

    def test_proc_is_registered_while_running(self):
        """登记必须发生在解压进行中：否则强制关窗时根本不知道该结束谁。"""
        proc = self._proc(555)
        seen = {}
        calls = []

        def read(size):
            # 读输出时 7z 正在跑：此刻必须已在登记表里
            seen["during"] = dict(engine._ACTIVE_7Z)
            calls.append(1)
            return b"ok\r\n" if len(calls) == 1 else b""

        proc.stdout.read.side_effect = read
        with mock.patch.object(engine.subprocess, "Popen", return_value=proc):
            engine.run_7z("7z", ["t", "x.7z"], on_progress=lambda pct: None)
        self.assertIn(555, seen["during"], "解压进行中必须已登记 pid")
        self.assertEqual({}, engine._ACTIVE_7Z, "结束后必须注销")

    def test_registry_is_clean_after_normal_run(self):
        proc = self._proc(99)
        with mock.patch.object(engine.subprocess, "Popen", return_value=proc):
            proc.stdout.read.side_effect = [b"ok\r\n", b""]
            engine.run_7z("7z", ["t", "x.7z"], on_progress=lambda pct: None)
        self.assertEqual({}, engine._ACTIVE_7Z, "正常结束后不应残留登记")


class VanishedDataDirTests(EngineTestBase):
    """运行目录在运行期间消失时，各写入点必须自动重建父目录。

    真实报错：「[Errno 2] No such file or directory: ...\\config.tmp」。
    exe 版数据目录落在 %TEMP% 下，会被清理工具或用户手动删掉。
    """

    def test_save_state_recreates_missing_parent(self):
        gone = self.root / "已消失" / "批量解压助手"
        with mock.patch.object(engine, "STATE_FILE", gone / "state.json"):
            engine.save_state({"k": {"version": engine.STATE_VERSION}})
            self.assertTrue((gone / "state.json").is_file())
            # 再读回，确认是合法 JSON
            with open(gone / "state.json", encoding="utf-8-sig") as fh:
                self.assertIn("k", json.load(fh))

    def test_save_hashcache_recreates_missing_parent(self):
        gone = self.root / "已消失2"
        cache = {"version": engine.HASHCACHE_VERSION, "rounds": 0,
                 "entries": {}}
        with mock.patch.object(engine, "HASHCACHE_FILE", gone / "hashcache.json"):
            engine.save_hashcache(cache)
            self.assertTrue((gone / "hashcache.json").is_file())

    def test_append_targets_recreates_missing_parent(self):
        gone = self.root / "已消失3"
        with mock.patch.object(engine, "TARGETS_FILE", gone / "targets.txt"):
            engine.append_targets([r"D:\结果\a", r"D:\结果\b"], self.log)
            self.assertTrue((gone / "targets.txt").is_file(),
                            "目录消失后追加凭据也应重建父目录")
            self.assertIn(r"D:\结果\a",
                          (gone / "targets.txt").read_text(encoding="utf-8"))

    def test_compact_targets_missing_dir_is_silent_noop(self):
        """目录已消失时「没有文件可压实」是正常状态：静默返回，绝不可抛错。"""
        gone = self.root / "已消失4"
        with mock.patch.object(engine, "TARGETS_FILE", gone / "targets.txt"):
            engine.compact_targets(self.log)  # 不抛异常即通过
        self.assertFalse((gone / "targets.txt").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
