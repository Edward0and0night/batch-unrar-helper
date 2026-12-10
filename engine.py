# -*- coding: utf-8 -*-
"""批量解压助手 —— 核心逻辑。

流程：扫描 → 预测试(7z t) → 冲突预判 → 空间检查 → 解压到暂存目录(7z x) → 归位 → (可选)删除原包。
删除只发生在「预测试通过 + 解压退出码为 0 + 暂存非空 + 归位成功 + 结果指纹校验通过」全部满足之后；
任何一步失败都保留原包并写日志。仅支持 RAR（散装单包、新式 .partN.rar 分卷、老式 .rar+.rNN 分卷）。
"""
from __future__ import annotations

import argparse
import codecs
import ctypes
import hashlib
import json
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from dataclasses import dataclass
from pathlib import Path

APP_NAME = "批量解压助手"


# ---------------------------------------------------------------- 运行目录（v5.0）
# 打包成 exe 后 `__file__` 指向 PyInstaller 的临时解压目录（每次启动随机、退出即删），
# 若继续沿用会把 state/config/logs 写进那个临时目录 —— 用户每次启动都会丢失全部记忆。
# 因此 frozen 时改用 %LOCALAPPDATA%\批量解压助手\；源码运行时保持「文件旁边」不变，
# 既有回归测试对 STATE_FILE 等常量的 patch 全部继续有效。
def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _data_dir() -> Path:
    if not _is_frozen():
        return Path(__file__).resolve().parent
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    root = Path(base) if base else Path.home()
    d = root / APP_NAME
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass  # 目录建不出来时由下游各写入点各自报错，这里不吞掉信息
    return d


APP_DIR = _data_dir()
LOG_DIR = APP_DIR / "logs"
STATE_FILE = APP_DIR / "state.json"
STAGING_PREFIX = "__unpack_tmp_"
CONFLICT_PREFIX = "__解压冲突_"  # 冲突保留目录前缀：扫描时与暂存目录同等跳过
# 指纹缓存与防重扫名册都是独立于 state.json 的侧车文件：state 要瘦身（v2 起就为此
# 从逐文件清单改为整树摘要），加速/凭据类数据不能跟着它一起膨胀。
HASHCACHE_FILE = APP_DIR / "hashcache.json"
TARGETS_FILE = APP_DIR / "targets.txt"

SEVENZIP_CANDIDATES = (
    r"C:\Program Files\7-Zip\7z.exe",
    r"C:\Program Files (x86)\7-Zip\7z.exe",
)

# ---------------------------------------------------------------- 自带 7-Zip（v5.0）
# exe 内嵌 7z.exe + 7z.dll（LGPL，未修改、独立进程调用、随附 License.txt）。
# 首次运行把它们释放到运行目录的 bin\7z-<版本>\，之后一律从磁盘调用：
#   · 不依赖 %TEMP% 的 onefile 解压目录（企业策略常禁止从 TEMP 执行 exe）；
#   · 目录带版本号，将来升 7-Zip 不会覆盖旧文件；
#   · 用户真正可以手动替换那两个文件，LGPL 的「可替换」要求无争议。
BUNDLED_7Z_VERSION = "26.06"
BUNDLED_FILES = ("7z.exe", "7z.dll", "License.txt")

RAR_SUFFIX = ".rar"
PART_NEW_RE = re.compile(r"^(?P<base>.+)\.part(?P<num>\d+)\.rar$", re.IGNORECASE)
NON_RAR_ARCHIVE_EXTS = {".zip", ".7z"}
SPLIT_ARCHIVE_EXTS = {".001", ".z01"}
# v4.2 格式扩展（默认关闭）：开关打开后这些格式按与 RAR 完全相同的闸门处理。
# 7z/zip 分卷（.7z.001 / .zip.001 / .z01）的首卷就是 .001/.z01 本身，
# 续卷由 7z 自动寻找，归组/删除时按数字序全收。
EXTRA_SINGLE_EXTS = {".zip", ".7z"}
EXTRA_FIRST_EXTS = {".001", ".z01"}
NUM_SPLIT_RE = re.compile(r"^(?P<base>.+)\.(?P<num>\d{3,})$", re.IGNORECASE)
ZIP_PART_RE = re.compile(r"^(?P<base>.+)\.z(?P<num>\d{2,})$", re.IGNORECASE)
SUBPROCESS_TIMEOUT = 6 * 3600
SPACE_MARGIN = 64 * 1024 * 1024
CREATE_NO_WINDOW = 0x08000000
# 真实 7z -bsp1 的多文件输出是「100% 260 - src\f259.bin」（% 后跟文件序号），
# 旧正则要求 % 后只能是空白或 "-，漏掉了大多数进度行；改为行首锚定的前缀匹配。
PROGRESS_LINE_RE = re.compile(r"^\s*(\d{1,3})%(?=\s|$)")

STATE_VERSION = 3
ARCHIVED_KEEP = 400          # 原包已删除的瘦记录最多保留多少条
MAX_PATH_SAFE = 240          # 未开启长路径支持时，单条路径的安全上限
LOG_KEEP = 50                # logs 目录保留的最近日志数
BACKUP_KEEP = 3              # 损坏现场保留份数：.bak / .bak.1 / .bak.2（state 与 config 共用）
HASHCACHE_VERSION = 1
HASHCACHE_KEEP = 20000       # 指纹缓存条目上限，防止 hashcache.json 无限膨胀
HASHCACHE_FULL_EVERY = 10    # 每 N 轮强制一次全量复验并刷新缓存


class CollisionError(Exception):
    """目标位置已存在同名文件夹。"""


def find_7z() -> str:
    for p in SEVENZIP_CANDIDATES:
        if os.path.isfile(p):
            return p
    return shutil.which("7z") or ""


def normcase(p: Path | str) -> str:
    return os.path.normcase(str(p))


# ---------------------------------------------------------------- 7z 调用

def _decode_out(data: bytes) -> str:
    for enc in ("utf-8", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("gbk", errors="replace")


def _terminate(proc: subprocess.Popen) -> None:
    try:
        proc.terminate()
        proc.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


# ---------------------------------------------------------------- 活动 7z 进程登记
# 强制关窗（解压助手.pyw 的 CLOSE_FORCE_AFTER_S）时要把还在跑的 7z 一并结束，否则它会
# 成为孤儿进程继续写暂存目录、占着原包。只登记本程序自己 Popen 出来的进程：
# 按映像名（taskkill /IM 7z.exe）杀会误伤用户同时在跑的其他解压任务。
_ACTIVE_7Z: dict[int, tuple[subprocess.Popen, str]] = {}
_ACTIVE_7Z_LOCK = threading.Lock()


def _register_7z(proc: subprocess.Popen, label: str) -> None:
    # 登记纯属记账，拿不到 pid 就不登记：绝不能让记账问题打断解压主流程。
    pid = getattr(proc, "pid", None)
    if pid is None:
        return
    with _ACTIVE_7Z_LOCK:
        _ACTIVE_7Z[pid] = (proc, label)


def _unregister_7z(proc: subprocess.Popen) -> None:
    pid = getattr(proc, "pid", None)
    if pid is None:
        return
    with _ACTIVE_7Z_LOCK:
        _ACTIVE_7Z.pop(pid, None)


def kill_active_7z() -> list[str]:
    """尽力结束本程序还在跑的 7z，返回每项的「pid（说明）」供日志记录。

    只动自己登记过的 pid；Windows 上用 taskkill /T /F 连子进程一起结束（7z 的
    子进程同样不该留在暂存目录里写文件）。失败一律静默：窗口该关还是要关。
    """
    with _ACTIVE_7Z_LOCK:
        active = [(pid, proc, label) for pid, (proc, label) in _ACTIVE_7Z.items()]
    killed: list[str] = []
    for pid, proc, label in active:
        if os.name == "nt":
            try:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL,
                               creationflags=CREATE_NO_WINDOW, timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            proc.kill()
        except OSError:
            pass
        killed.append(f"{pid}（{label}）" if label else str(pid))
    return killed


def run_7z(sevenzip: str, args: list[str], timeout: int = SUBPROCESS_TIMEOUT, *,
           on_progress=None, stop_check=None):
    """调用 7z。给了 on_progress/stop_check 时改用流式读取，可汇报百分比并即时中断。

    返回 (退出码, 输出文本)。退出码约定：-1 超时，-2 无法启动，-3 被用户停止。
    """
    cmd = [sevenzip, *args, "-sccUTF-8"]
    if on_progress is None and stop_check is None:
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW,  # 避免 GUI 运行时弹黑框
            )
        except OSError as exc:
            return -2, f"无法启动 7z：{exc}"
        # 这条路径同样要登记：强制关窗时挂住的 7z 不管走哪个分支都该被结束。
        _register_7z(proc, " ".join(args[:2]))
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _terminate(proc)
            return -1, "执行超时"
        finally:
            _unregister_7z(proc)
        return proc.returncode, _decode_out(out or b"")

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW,
            bufsize=0,
        )
    except OSError as exc:
        return -2, f"无法启动 7z：{exc}"

    _register_7z(proc, " ".join(args[:2]))
    try:
        return _stream_7z(proc, timeout, on_progress, stop_check)
    finally:
        _unregister_7z(proc)


def _stream_7z(proc: subprocess.Popen, timeout: int, on_progress, stop_check):
    """流式读取已启动的 7z（run_7z 的流式分支拆出来，好让登记/注销包住整段）。"""
    if stop_check and stop_check():
        _terminate(proc)
        return -3, "已按请求停止"

    blocks: queue.Queue = queue.Queue()

    def _reader() -> None:
        try:
            while True:
                block = proc.stdout.read(4096)
                if not block:
                    break
                blocks.put(block)
        except (OSError, ValueError):
            pass
        finally:
            blocks.put(None)

    threading.Thread(target=_reader, daemon=True).start()

    text_parts: list[str] = []
    pending = b""
    last_pct = -1
    deadline = time.monotonic() + timeout
    # -sccUTF-8 已强制 7z 输出 UTF-8，流式分支用增量解码器按行续解：
    # 按 4096 分块读到的字节会把多字节字符劈在块边界上，逐段独立解码会各自
    # replace 成乱码；增量解码器会把不完整的尾部留到下一段拼回去。
    decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def emit(segment: bytes) -> None:
        nonlocal last_pct
        text = decoder.decode(segment)
        m = PROGRESS_LINE_RE.match(text)
        if m:
            pct = min(100, int(m.group(1)))
            if pct != last_pct:
                last_pct = pct
                if on_progress:
                    try:
                        on_progress(pct)
                    except Exception:
                        pass
            return
        if text.strip():
            text_parts.append(text)

    stopped = timed_out = False
    while True:
        if stop_check and stop_check():
            stopped = True
            _terminate(proc)
            break
        if time.monotonic() > deadline:
            timed_out = True
            _terminate(proc)
            break
        try:
            block = blocks.get(timeout=0.2)
        except queue.Empty:
            continue
        if block is None:
            break
        pending += block
        segments = re.split(rb"[\r\n]", pending)
        pending = segments.pop()
        for seg in segments:
            emit(seg)
    if pending:
        emit(pending)
    tail = decoder.decode(b"", final=True)  # 冲出编码残尾，避免结尾字符静默丢失
    if tail:
        text_parts.append(tail)

    try:
        rc = proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        _terminate(proc)
        rc = -1
    finally:
        try:
            proc.stdout.close()
        except (OSError, AttributeError):
            pass
    # 停止标志一旦置位就以它为准：进程可能恰好在此刻自己结束（退出码 0），
    # 但结果并不完整，不能当成成功。
    if stopped or (stop_check and stop_check()):
        return -3, "已按请求停止"
    if timed_out:
        return -1, "执行超时"
    return rc, "\n".join(text_parts)


def classify_error(out: str) -> str:
    low = out.lower()
    if "wrong password" in low or "can not open encrypted archive" in low:
        return "密码错误"
    if "missing volume" in low:
        return "分卷缺失"
    if "command line error" in low or "too short switch" in low:
        return "7z 命令行参数错误（密码可能含特殊字符）"
    if "cannot find" in low or "the system cannot find" in low or "cannot open the file as" in low:
        return "文件缺失或无法打开（分卷没下齐 / 文件损坏？）"
    if "crc failed" in low or "crc error" in low or "data error" in low:
        return "数据损坏（CRC 校验失败）"
    # 「encrypted」要先于「unsupported」判断：7z 对加密包也可能报 unsupported method，
    # 真正的原因是需要密码，按「格式不支持」提示会误导用户去换软件。
    if "encrypted" in low or "enter password" in low:
        return "密码错误或需要密码"
    if "unsupported" in low:
        return "格式不支持"
    lines = [x.strip() for x in out.strip().splitlines() if x.strip()]
    tail = " / ".join(lines[-3:])[:150]
    return f"失败：{tail}" if tail else "失败（原因未知）"


def parse_slt(out: str) -> list[dict[str, str]]:
    """解析 `7z l -slt` 的逐条目清单。"""
    entries: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    started = False
    for raw in out.splitlines():
        line = raw.rstrip()
        if line.startswith("----------"):
            started = True
            continue
        if not started:
            continue
        if line.startswith("Path = "):
            if current:
                entries.append(current)
            current = {"Path": line[7:]}
        elif current is not None and " = " in line:
            name, _, value = line.partition(" = ")
            current[name.strip()] = value.strip()
    if current:
        entries.append(current)
    return entries


def summarize_entries(entries: list[dict[str, str]]) -> tuple[int, dict[str, bool]]:
    """从清单得到 (解压后总字节数, {顶层名: 是否为文件夹})。"""
    total = 0
    tops: dict[str, bool] = {}
    for entry in entries:
        path = entry.get("Path", "")
        parts = [p for p in re.split(r"[\\/]", path) if p]
        if not parts:
            continue
        is_dir = entry.get("Attributes", "").upper().startswith("D")
        if not is_dir:
            size = entry.get("Size", "").replace(",", "")
            if size.isdigit():
                total += int(size)
        if len(parts) == 1:
            tops.setdefault(parts[0], is_dir)
        else:
            tops[parts[0]] = True
    return total, tops


def probe_entries(sevenzip: str, password: str, first_volume: Path, *,
                  stop_check=None) -> tuple[int, dict[str, bool], list[dict[str, str]]]:
    """一次 `l -slt` 同时拿到解压总量、顶层结构（冲突预判）和完整清单（长路径预检）。
    stop_check 透传给 run_7z：超大包清单也可能要几十秒，停止要能即时中断。"""
    rc, out = run_7z(sevenzip, ["l", "-slt", f"-p{password}", str(first_volume)],
                     stop_check=stop_check)
    if rc != 0:
        return -1, {}, []
    entries = parse_slt(out)
    total, tops = summarize_entries(entries)
    return total, tops, entries


def _unsafe_entry_path(rel: str) -> bool:
    """清单条目是否会写出解压目标目录之外。

    拒绝四类：
      · 盘符开头（C:\\abs.txt / D:rel.txt）——绝对或盘符相对；
      · UNC / 设备路径（\\\\srv\\share / \\\\?\\C:\\x）——双前导分隔符；
      · **根相对路径**（\\evil.txt 或 /evil.txt）——单个前导分隔符。Windows 上它
        不是「当前目录下的合法相对名」，而是按当前盘的根解析；把它当相对路径
        交给 7z，解压就会写到目标目录之外（这正是归档根相对路径预检的漏洞）；
      · 含「..」整段的上跳段。

    7z 自身理论上会拒绝这类条目，这里独立再拦一层（纵深防御，不依赖 7z 的行为）。
    注意「..」必须整段匹配，点开头的普通文件名（..something.txt / a..b\\file）不误伤。
    """
    if not rel or not rel.strip():
        return False
    p = rel.replace("/", "\\")
    if re.match(r"^[A-Za-z]:", p):
        return True
    if p.startswith("\\\\"):
        return True
    # 单个前导分隔符 = 根相对（盘根），不是解压目标内的相对路径。
    if p.startswith("\\"):
        return True
    return ".." in p.split("\\")


def predict_target(result_parent: Path, base: str, tops: dict[str, bool]) -> Path:
    """按 _normalize 的规则预判结果落位，用于解压前发现同名冲突。"""
    if len(tops) == 1:
        (name, is_dir), = tops.items()
        if is_dir:
            return result_parent / name
    return result_parent / base


def _unique_target(parent: Path, name: str) -> Path:
    """冲突自动改名：名__2、名__3… 直到不重名。
    exists() 与后续 rename 之间理论上仍有竞态，_normalize 的调用方
    保留 CollisionError 兜底（撞上就保留冲突目录，绝不覆盖）。"""
    n = 2
    while True:
        candidate = parent / f"{name}__{n}"
        if not candidate.exists():
            return candidate
        n += 1


def long_paths_enabled() -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
            return bool(winreg.QueryValueEx(key, "LongPathsEnabled")[0])
    except (ImportError, OSError):
        return True  # 查不到就当作支持，不误拦


def longest_relative_path(entries: list[dict[str, str]]) -> str:
    longest = ""
    for entry in entries:
        path = entry.get("Path", "")
        if len(path) > len(longest):
            longest = path
    return longest


PATH_SEPARATOR = ";"


def split_paths(text: str) -> list[str]:
    """把「用分号分隔的多个文件夹」拆成列表。

    分号是 Windows 的 PATH 分隔符，用户在资源管理器里复制多个文件夹的路径时
    拿到的就是这种格式，所以直接沿用。也兼容换行分隔（方便粘贴一列路径）。
    """
    if not text:
        return []
    parts = re.split(r"[;\r\n]+", text)
    return [p.strip().strip('"') for p in parts if p.strip().strip('"')]


def join_paths(paths: list[str]) -> str:
    return PATH_SEPARATOR.join(p for p in paths if p)


# ---------------------------------------------------------------- 扫描

@dataclass
class Job:
    first_volume: Path   # 交给 7z 的第一个卷（单包就是它自己）
    parent: Path         # 压缩包所在的文件夹（分卷集=数字子文件夹）
    base: str            # 基础名（去掉 .partN.rar / .rar 后缀）
    kind: str            # single | split_new | split_old | extra_single | split_num | split_zip
    result_parent: Path  # 解压结果的落位文件夹
    root: Path | None = None  # 扫描根目录：「清理空包装箱」的删除边界，老调用可为 None
    # v5.1：扫描阶段显式识别的卷集合（连续数字链 + 伴随的 .rev），删除只认它，
    # 绝不在删除时用宽泛正则重新猜测同基数文件（否则会把 pack.7z.999 这类普通
    # 用户文件一起删掉）。老调用不传 = None，删除时按连续性裁剪重新识别。
    volumes: list[Path] | None = None

    @property
    def job_id(self) -> str:
        """任务的稳定身份：由首卷路径派生，绝不拿显示文本当身份。"""
        return normcase(self.first_volume)


def _sevenzip_registry_path() -> str:
    """从注册表找 7-Zip 安装目录（固定路径都没命中时的第三候选）。"""
    try:
        import winreg
    except ImportError:
        return ""
    for hive, key_path in (
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\7-Zip"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\7-Zip"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\7-Zip")):
        try:
            with winreg.OpenKey(hive, key_path) as key:
                base = winreg.QueryValueEx(key, "Path")[0]
            exe = Path(str(base)) / "7z.exe"
            if exe.is_file():
                return str(exe)
        except OSError:
            continue
    return ""


def _bundled_dir() -> Path:
    """自带 7-Zip 的目标目录：运行目录下的 bin\7z-<版本>\（不是 exe 内部）。"""
    return APP_DIR / "bin" / f"7z-{BUNDLED_7Z_VERSION}"


def _meipass_dir() -> Path | None:
    """PyInstaller onefile 的内嵌资源目录；源码运行时为 None。"""
    base = getattr(sys, "_MEIPASS", None)
    return Path(base) if base else None


def ensure_bundled_7z() -> str:
    """把 exe 内嵌的 7-Zip 释放到运行目录，返回 7z.exe 路径（失败返回空串）。

    仅在 frozen 且内嵌资源存在时动作；源码运行 / 已释放且完整时直接返回。
    释放是尽力而为：任何 OSError 都不抛，交给下游 `find_7z()` 回落到
    系统安装路径，最后才由 run_scan 明确报「未找到 7-Zip」。
    """
    target = _bundled_dir()
    exe = target / "7z.exe"
    try:
        if exe.is_file() and (target / "7z.dll").is_file():
            return str(exe)
    except OSError:
        pass
    src = _meipass_dir()
    if src is None:
        return ""
    try:
        target.mkdir(parents=True, exist_ok=True)
        for name in BUNDLED_FILES:
            origin = src / name
            if not origin.is_file():
                continue
            # 先写临时文件再原子替换：中途失败不会留下半个 7z.dll
            tmp = target / f"{name}.tmp"
            shutil.copyfile(origin, tmp)
            os.replace(tmp, target / name)
    except OSError:
        return str(exe) if exe.is_file() else ""
    return str(exe) if exe.is_file() else ""


def _bundled_7z_path() -> str:
    """已释放的自带 7-Zip 路径（优先）；未释放/不完整时返回空串。"""
    exe = _bundled_dir() / "7z.exe"
    try:
        if exe.is_file() and (_bundled_dir() / "7z.dll").is_file():
            return str(exe)
    except OSError:
        pass
    return ""


def find_7z(custom: str = "") -> str:
    """定位 7z.exe：用户自定义路径 > 自带（已释放）> 固定安装路径 > 注册表 > PATH。
    自定义路径给了但不存在时不静默回落——返回空串，让调用方明确报错。"""
    if custom:
        p = Path(custom)
        return str(p) if p.is_file() else ""
    bundled = _bundled_7z_path()
    if bundled:
        return bundled
    for p in SEVENZIP_CANDIDATES:
        if os.path.isfile(p):
            return p
    reg = _sevenzip_registry_path()
    if reg:
        return reg
    return shutil.which("7z") or ""


# ---------------------------------------------------------------- 分卷集合（v5.1 P0-1）
# 分卷只按「从第 1 卷开始的连续序列」识别；删除阶段只删扫描阶段明确纳入的卷。
# 宽泛正则（例如 ^base\.\d{3,}$）会把 pack.7z.999 这类同基数普通文件一并收进来，
# 一旦开启删除就是数据丢失，因此这里一律做连续性裁剪。

def _contiguous_prefix(items: list[tuple[int, Path]]) -> list[tuple[int, Path]]:
    """把 (序号, 路径) 排序后只保留从 1 开始的连续前缀，遇缺口立即停止。

    items 里的序号必须 >= 1；空列表返回空列表。
    """
    ordered = sorted(items, key=lambda x: x[0])
    out: list[tuple[int, Path]] = []
    want = 1
    for num, path in ordered:
        if num < want:
            continue  # 重复序号（不同大小写等）：保留第一个
        if num != want:
            break  # 缺口：后续全部不纳入
        out.append((num, path))
        want += 1
    return out


# split_old 的扩展名 -> 全局序号（.rar 视为第 0 卷，.rNN 为 1+NN，.sNN 为 101+NN…）
_OLD_SUFFIX_ORDER = {c: i * 100 for i, c in enumerate("rstuvwxyz")}


def _series_candidates(parent: Path, base: str, kind: str) -> list[tuple[int, Path]]:
    """按 kind 列出同基数候选卷及其序号（不含 .rev）。

    只负责「同类文件有哪些」，连续性由 _series_chain 负责。
    """
    pat = re.escape(base)
    out: list[tuple[int, Path]] = []
    if kind == "split_new":
        vol_re = re.compile(rf"^{pat}\.part(?P<num>\d+)\.rar$", re.IGNORECASE)
    elif kind == "split_num":
        vol_re = re.compile(rf"^{pat}\.(?P<num>\d{{3,}})$", re.IGNORECASE)
    elif kind == "split_zip":
        vol_re = re.compile(rf"^{pat}(?:\.zip|\.z(?P<num>\d{{2,}}))$", re.IGNORECASE)
    elif kind == "split_old":
        vol_re = re.compile(rf"^{pat}(?P<ext>\.[r-z]\d\d|\.rar)$", re.IGNORECASE)
    else:
        return out
    try:
        children = list(parent.iterdir())
    except OSError:
        return out
    for f in children:
        if not f.is_file():
            continue
        m = vol_re.match(f.name)
        if not m:
            continue
        if kind == "split_zip":
            if f.name.lower().endswith(".zip"):
                num = 1  # 主 .zip 文件 = 第 1 卷（7z 从它读目录）
            else:
                num = int(m.group("num")) + 1  # .z01 是第 2 卷
        elif kind == "split_old":
            ext = m.group("ext").lower()
            if ext == ".rar":
                num = 1  # 老式 .rar 是第 1 卷
            else:
                # .r00 是第 2 卷，.s00 是第 102 卷……（每 100 个字母进位）
                num = 2 + _OLD_SUFFIX_ORDER[ext[1]] + int(ext[2:])
        else:
            num = int(m.group("num"))
        out.append((num, f))
    return out


def _series_chain(parent: Path, base: str, kind: str) -> list[Path]:
    """该任务真实的分卷链：连续前缀 + （仅当链存在时）伴随的 .rev 恢复卷。

    返回按序号升序的路径列表；`.rev` 附加在末尾（删除顺序上它无所谓先后，
    首卷由调用方排在最后）。
    """
    chain = [p for _num, p in _contiguous_prefix(_series_candidates(parent, base, kind))]
    if not chain:
        return []
    if kind in ("split_new", "split_old"):
        pat = re.escape(base)
        rev_re = (re.compile(rf"^{pat}(\.part\d+)?(\.rar)?\.rev$", re.IGNORECASE)
                  if kind == "split_new"
                  else re.compile(rf"^{pat}\.rev$", re.IGNORECASE))
        try:
            children = list(parent.iterdir())
        except OSError:
            children = []
        chain.extend(sorted((f for f in children if f.is_file() and rev_re.match(f.name)),
                            key=lambda p: p.name.lower()))
    return chain


def _below(root: Path, path: Path) -> bool:
    """path 解析后是否仍位于 root 之内（同级或更浅都不算）。"""
    try:
        r = normcase(root.resolve())
        p = normcase(path.resolve())
    except OSError:
        return False
    if r == p:
        return False
    return p.startswith(r + os.sep)


FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _is_reparse_point(p: Path) -> bool:
    """是否为 Windows reparse point（Junction / 目录符号链接 / 文件符号链接 / mount point）。

    优先用 lstat 的 st_file_attributes（Python 3.8+ Windows），拿不到时回落
    os.path.islink。lstat 本身不跟随链接，这正是我们要的语义。
    """
    try:
        st = os.lstat(p)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0) or 0
    if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    try:
        return os.path.islink(p)
    except OSError:
        return False


def _safe_walk_files(root: Path, stop_check=None) -> list[Path]:
    """递归列出 root 下的普通文件，绝不进入 reparse point 目录、也不收符号链接文件。

    结果树的指纹与「结果搬家」的候选匹配都基于这个枚举：跟随一个指向外部
    目录的 Junction 会把别人的文件算进结果摘要，删除模式下更危险。

    P1（复核）：root 自身也可能是 reparse point（例如历史结果目录被替换成指向
    外部目录的 Junction）。此时必须先拒绝遍历——否则 scandir(root) 会穿过链接
    把链接目标里的文件当成本任务的结果文件，删除模式下就会误删原压缩包。
    """
    files: list[Path] = []
    if _is_reparse_point(root):
        return []  # root 本身是链接/挂载点：拒绝遍历，绝不把外部文件算作结果
    pending = [root]
    while pending:
        if stop_check is not None and stop_check():
            raise InterruptedError("用户停止（结果树枚举已中断）")
        d = pending.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for ent in entries:
            path = Path(ent.path)
            try:
                if ent.is_symlink() or _is_reparse_point(path):
                    continue  # 链接一律不跟随、不算作结果文件
                if ent.is_dir(follow_symlinks=False):
                    pending.append(path)
                elif ent.is_file(follow_symlinks=False):
                    files.append(path)
            except OSError:
                continue
    return files


def _collect_from_files(entries: list[Path], parent: Path, root: Path,
                        jobs: list[Job], notices: list[str],
                        output_dir: Path | None = None,
                        extra_formats: bool = False) -> None:
    """output_dir 为空时保持原行为：单包落在原处、分卷集落到根目录。
    指定了 output_dir 时，所有结果统一放进该文件夹。
    root 是扫描根目录，记录在任务上：「清理空包装箱」时用它守住删除边界。
    extra_formats=True 时额外处理 zip/7z/001/z01（v4.2，默认关闭）。"""
    parts_by_base: dict[str, list[tuple[int, Path]]] = {}
    num_by_base: dict[str, list[tuple[int, Path]]] = {}
    zip_by_base: dict[str, list[tuple[int, Path]]] = {}
    for f in entries:
        if not f.is_file() or f.name.startswith(STAGING_PREFIX):
            continue
        ext = f.suffix.lower()
        if ext == RAR_SUFFIX:
            m = PART_NEW_RE.match(f.name)
            if m:
                parts_by_base.setdefault(m.group("base"), []).append(
                    (int(m.group("num")), f))
                continue
            if f.with_name(f.stem + ".r00").is_file():
                chain = _series_chain(parent, f.stem, "split_old")
                jobs.append(Job(f, parent, f.stem, "split_old",
                                output_dir or root, root=root,
                                volumes=chain or [f]))
            else:
                # 单包默认解压到它自己所在的文件夹，绝不把分类文件夹当成包装箱清掉。
                jobs.append(Job(f, parent, f.stem, "single",
                                output_dir or parent, root=root, volumes=[f]))
        elif extra_formats and ext in EXTRA_SINGLE_EXTS:
            if ext == ".zip" and f.with_name(f.stem + ".z01").is_file():
                continue  # zip 分卷的主文件：由下面 split_zip 归组，别当单包
            jobs.append(Job(f, parent, f.stem, "extra_single",
                            output_dir or parent, root=root, volumes=[f]))
        elif extra_formats and ext in EXTRA_FIRST_EXTS:
            m = NUM_SPLIT_RE.match(f.name)
            if m and int(m.group("num")) == 1:
                num_by_base.setdefault(m.group("base"), []).append((1, f))
            elif ext == ".z01":
                zip_by_base.setdefault(f.stem, []).append((1, f))
            else:
                notices.append(f"分卷缺少第 1 卷，未处理：{f}")
        elif extra_formats and (m := NUM_SPLIT_RE.match(f.name)) \
                and int(m.group("num")) > 1:
            # 续卷只在第 1 卷也在场时才归组：孤立的 .002/.003 可能是
            # 用户自己的数据文件，绝不能凭数字后缀就当压缩包处理。
            if (parent / f"{m.group('base')}.001").is_file():
                num_by_base.setdefault(m.group("base"), []).append(
                    (int(m.group("num")), f))
        elif extra_formats and (m := ZIP_PART_RE.match(f.name)):
            zip_by_base.setdefault(m.group("base"), []).append(
                (int(m.group("num")), f))
        elif ext in NON_RAR_ARCHIVE_EXTS:
            notices.append(f"发现非 RAR 压缩包（可在设置中开启扩展格式支持）：{f}")
        elif ext in SPLIT_ARCHIVE_EXTS:
            notices.append(f"发现非 RAR 分卷（可在设置中开启扩展格式支持）：{f}")
    for base, parts in sorted(parts_by_base.items()):
        parts.sort(key=lambda x: x[0])
        if parts[0][0] != 1:
            notices.append(f"分卷缺少第 1 卷，未处理：{parent / base}")
            continue
        chain = _series_chain(parent, base, "split_new")
        if len(chain) < len({p for _, p in parts}):
            notices.append(f"数字分卷不连续，只纳入连续前缀：{parent / base}")
        jobs.append(Job(chain[0], parent, base, "split_new",
                        output_dir or root, root=root, volumes=chain))
    for base, parts in sorted(num_by_base.items()):
        parts.sort(key=lambda x: x[0])
        if parts[0][0] != 1:
            continue  # 孤立的 .002/.003 不是本任务的卷
        chain = _series_chain(parent, base, "split_num")
        if len(chain) < len({p for _, p in parts}):
            notices.append(f"数字分卷不连续，只纳入连续前缀：{parent / base}")
        jobs.append(Job(chain[0], parent, base, "split_num",
                        output_dir or root, root=root, volumes=chain))
    for base, parts in sorted(zip_by_base.items()):
        parts.sort(key=lambda x: x[0])
        chain = _series_chain(parent, base, "split_zip")
        # .zip 主文件在时由它当首卷（7z 从主文件读目录），不在则 .z01 也能开
        if not chain:
            continue
        first = parent / f"{base}.zip"
        first = first if first.is_file() else chain[0]
        if len(chain) < len({p for _, p in parts}):
            notices.append(f"数字分卷不连续，只纳入连续前缀：{parent / base}")
        jobs.append(Job(first, parent, base, "split_zip",
                        output_dir or root, root=root, volumes=chain))


def scan_roots(roots: list[Path], skip_dirs: set[str], output_dir: Path | None = None,
               extra_formats: bool = False):
    """只扫描根目录散文件 + 每个直接子文件夹里的文件（对应下载器的目录布局）。

    绝不进入 Junction / 目录符号链接 / reparse point：否则扫描会「穿过」链接把
    外部目录里的压缩包当成任务，删除模式下就会动到用户选定范围之外的数据。
    """
    jobs: list[Job] = []
    notices: list[str] = []
    seen_roots: set[str] = set()
    for root in roots:
        try:
            root = root.resolve()
        except OSError:
            pass
        if not root.is_dir():
            notices.append(f"文件夹不存在，已跳过：{root}")
            continue
        key = normcase(root)
        if key in seen_roots:
            continue
        seen_roots.add(key)
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError as exc:
            notices.append(f"无法读取文件夹 {root}：{exc}")
            continue
        # 根目录散落的包：符号链接文件不作为任务候选（可能指向根外）。
        entries = [p for p in entries if not _is_reparse_point(p)]
        _collect_from_files(entries, root, root, jobs, notices, output_dir,
                            extra_formats)
        for d in entries:
            # 暂存目录与「解压冲突_」保留目录都是程序自己留下的东西，
            # 里面的嵌套压缩包不能被当成新任务反复处理。
            # 冲突目录名是「包名__解压冲突_时间_随机」，标记在名字中间，用包含判断。
            if not d.is_dir() or d.name.startswith(STAGING_PREFIX) \
                    or CONFLICT_PREFIX in d.name:
                continue
            if normcase(d) in skip_dirs:
                continue  # 之前解压出来的结果文件夹，不往里扫描
            if _is_reparse_point(d):
                notices.append(f"跳过链接/挂载目录（不跟随）：{d}")
                continue
            try:
                sub = sorted(d.iterdir(), key=lambda p: p.name.lower())
            except OSError as exc:
                notices.append(f"无法读取子文件夹 {d}：{exc}")
                continue
            sub = [p for p in sub if not _is_reparse_point(p)]
            # 子文件夹里的分卷集：结果落位到根目录，而不是留在子文件夹里
            _collect_from_files(sub, d, root, jobs, notices, output_dir,
                                extra_formats)
    # 跨根目录去重 + 根目录 containment 复核（第二道防线：resolved 后仍在根外，
    # 说明中间有链接或路径异常，删除模式下绝不能收进任务）。
    uniq, seen_jobs = [], set()
    allowed_roots = [Path(r) for r in seen_roots]
    for j in jobs:
        k = normcase(j.first_volume)
        if k in seen_jobs:
            continue
        if not any(_below(r, j.first_volume) or normcase(r) == normcase(j.first_volume)
                   for r in allowed_roots):
            notices.append(f"压缩包不在扫描根目录之内，已跳过：{j.first_volume}")
            continue
        seen_jobs.add(k)
        uniq.append(j)
    return uniq, notices


def collect_volume_files(job: Job) -> list[Path]:
    """该任务成功解压后允许删除的全部文件。

    P0-1：删除集合只来自「扫描阶段已明确纳入的卷」（job.volumes）∩「此刻仍存在」，
    绝不在删除时用宽泛正则重新枚举同基数文件——目录里若有 pack.7z.999 这类
    普通用户文件，它既不在任务内，也就永远进不了删除集合。
    job.volumes 为 None（老式构造）时回落到连续链重新识别，仍不会收不连续的孤立文件。
    恢复卷 .rev 只在原链存在时附带，且不会被算成普通卷。
    """
    if job.kind in ("single", "extra_single"):
        return [job.first_volume]
    if job.volumes is not None:
        candidates = list(job.volumes)
    else:
        candidates = _series_chain(job.parent, job.base, job.kind)
    out: list[Path] = []
    for f in candidates:
        try:
            if f.is_file():
                out.append(f)
        except OSError:
            continue
    if not out:
        raise RuntimeError(f"没有找到可处理的原包：{job.parent}")
    # 首卷最后删除，清理中途失败时仍可在下轮扫描出任务。
    return sorted(out, key=lambda p: (normcase(p) == normcase(job.first_volume), p.name.lower()))


# ---------------------------------------------------------------- 状态记录

def load_state() -> dict:
    """读取已处理记录。
    内容损坏：先另存为 .bak 再当作空表，避免下一次保存把唯一的旧记录覆盖掉
    （target 是「结果目录不被重扫」的凭据）。
    文件读不出来（被占用/权限）：同样先尝试留一份 .bak，然后抛 RuntimeError——
    绝不能静默返回空表继续跑，否则本轮后续的 save_state 会把全部历史覆盖掉。
    P2-3：用 utf-8-sig 读取，兼容带 UTF-8 BOM 的合法 JSON——否则记事本另存过的
    state.json 会被误判为损坏、被挪成 .bak 并清空历史。
    现场按 .bak / .bak.1 / .bak.2 轮换保留最近 BACKUP_KEEP 份：只留一个 .bak 时，
    第二次损坏会直接顶掉第一次的现场。"""
    try:
        with open(STATE_FILE, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        return {}
    except OSError as exc:
        try:
            keep_backup(STATE_FILE)
        except OSError:
            pass  # 读都读不出来时多半也复制不了；现场仍在原文件里，不强行处理
        raise RuntimeError(f"state.json 无法读取（可能被其他程序占用）：{exc}") from exc
    except ValueError:
        pass
    # 走到这里 = 文件存在但内容不可用：留一份现场供人工排查。
    try:
        keep_backup(STATE_FILE, move=True)
    except OSError:
        pass
    return {}


def keep_backup(path: Path, *, move: bool = False, keep: int = BACKUP_KEEP) -> None:
    """把 path 留一份 .bak 现场，并保留最近 keep 份（.bak / .bak.1 / .bak.2）。

    move=True 挪走原文件：内容已损坏，留在原处只会被下一次保存覆盖；
    move=False 只复制：文件暂时读不出来，现场仍原样留在原文件里。
    新现场先落到 .bak.tmp，写成功了才轮换——读不出来的文件往往连续几轮都读不出来，
    若先轮换再复制，每失败一次就白白挤掉一份旧现场。
    失败抛 OSError，由调用方按各自原有的语义处理（state 抛错、config 静默）。
    """
    backup = path.with_suffix(".bak")
    staged = backup.with_name(backup.name + ".tmp")
    if move:
        os.replace(path, staged)
    else:
        shutil.copyfile(path, staged)
    rotate_backups(backup, keep)
    os.replace(staged, backup)


def rotate_backups(backup: Path, keep: int = BACKUP_KEEP) -> None:
    """为新现场腾出 .bak：.bak.1→.bak.2、.bak→.bak.1 依次后移，最旧的一份丢弃。

    从最旧的一格往前挪，某一步挪不动就停：再往前挪会把还没腾走的那份顶掉。
    停下时 .bak 原样留着，由调用方照旧覆盖——最坏也只是退回轮换之前的行为，
    绝不影响主流程。
    """
    slots = [backup] + [backup.with_name(f"{backup.name}.{i}")
                        for i in range(1, keep)]
    for newer, older in zip(reversed(slots[:-1]), reversed(slots[1:])):
        try:
            os.replace(newer, older)
        except FileNotFoundError:
            continue  # 这一格本来就空
        except OSError:
            return


def save_state(state: dict) -> None:
    # 运行目录可能在程序运行期间消失（exe 版落在 %TEMP% 下会被清理工具/用户删掉，
    # 便携版可能把文件夹整个移走）。写入前先确保父目录存在，否则 config.tmp /
    # state.tmp 会以「No such file or directory」失败，用户看到的就是保存失败弹窗。
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------- 指纹缓存（E-1）

def load_hashcache() -> dict:
    """读取指纹侧车缓存：normcase(路径) -> {size, mtime_ns, sha256}。
    任何损坏/缺字段都降级为空缓存——缓存只是加速，绝不能影响主流程。"""
    data = None
    try:
        with open(HASHCACHE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = None
    entries: dict = {}
    rounds = 0
    if isinstance(data, dict) and data.get("version") == HASHCACHE_VERSION:
        raw = data.get("entries")
        if isinstance(raw, dict):
            # P2-2：身份五元组齐全的条目才算有效；缺字段（旧版 size+mtime）
            # 一律丢弃，宁可下轮全量重算，也不拿不完整的缓存当命中。
            entries = {k: v for k, v in raw.items()
                       if isinstance(v, dict)
                       and isinstance(v.get("size"), int)
                       and isinstance(v.get("mtime_ns"), int)
                       and isinstance(v.get("ctime_ns"), int)
                       and isinstance(v.get("ino"), int)
                       and isinstance(v.get("dev"), int)
                       and isinstance(v.get("sha256"), str)}
        r = data.get("rounds")
        if isinstance(r, int) and r >= 0:
            rounds = r
    return {"version": HASHCACHE_VERSION, "rounds": rounds, "entries": entries}


def save_hashcache(cache: dict) -> None:
    """缓存落盘；失败完全静默——丢了缓存只是下轮变慢。
    条目超限时按写入顺序淘汰最旧的，把体积锁在 HASHCACHE_KEEP 以内。"""
    entries = cache.get("entries") or {}
    if len(entries) > HASHCACHE_KEEP:
        for key in list(entries)[:len(entries) - HASHCACHE_KEEP]:
            entries.pop(key, None)
    tmp = HASHCACHE_FILE.with_suffix(".tmp")
    try:
        HASHCACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": HASHCACHE_VERSION,
                       "rounds": int(cache.get("rounds", 0)),
                       "entries": entries}, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, HASHCACHE_FILE)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def _digest_summary(rows: list[tuple[str, int, str]]) -> dict:
    digest = hashlib.sha256()
    total = 0
    for rel, size, sha in rows:
        total += size
        digest.update(rel.encode("utf-8", "surrogatepass"))
        digest.update(b"\0")
        digest.update(str(size).encode())
        digest.update(b"\0")
        digest.update(sha.encode())
        digest.update(b"\n")
    return {"files": len(rows), "bytes": total, "sha256": digest.hexdigest()}


def _manifest_to_summary(manifest: dict) -> dict | None:
    """把旧版逐文件清单换算成整树摘要，旧记录无需重新解压即可继续命中。"""
    if not isinstance(manifest, dict) or not manifest:
        return None
    rows = []
    try:
        # 排序键与 tree_summary 完全一致（lower + 原样 tie-break），否则
        # 大小写敏感目录里迁移出的摘要可能与重算结果对不上。
        for rel in sorted(manifest, key=lambda k: (str(k).lower(), str(k))):
            info = manifest[rel]
            rows.append((str(rel), int(info["size"]), str(info["sha256"])))
    except (KeyError, TypeError, ValueError):
        return None
    return _digest_summary(rows)


def migrate_state(state: dict) -> bool:
    """旧版记录原地升级到当前格式；无法升级的保持原样（自然不会命中缓存）。"""
    changed = False
    for key, entry in list(state.items()):
        if not isinstance(entry, dict):
            state.pop(key, None)
            changed = True
            continue
        if entry.get("version") == STATE_VERSION:
            continue
        if entry.get("version") == 2 and isinstance(entry.get("manifest"), dict):
            summary = _manifest_to_summary(entry["manifest"])
            if summary is None:
                continue
            entry.pop("manifest", None)
            entry["summary"] = summary
            entry["version"] = STATE_VERSION
            changed = True
    return changed


def prune_state(state: dict, evicted: list[str] | None = None) -> bool:
    """原包已删除的历史条目压缩成瘦记录，避免 state.json 无限膨胀。

    不能直接删掉条目：target 还承担着「结果文件夹不再被扫描」的职责，
    丢了它，下次运行会把结果文件夹里的嵌套压缩包当成新任务。
    超过 ARCHIVED_KEEP 被挤出的瘦记录，target 会追加进 evicted（由调用方
    落到 targets.txt）：state 里没了，这份凭据不能跟着没。
    原包所在文件夹不可达（移动硬盘没插等）时一律保留，避免误判。
    """
    changed = False
    for key, entry in list(state.items()):
        if not isinstance(entry, dict) or entry.get("archived"):
            continue
        path = Path(key)
        target = Path(entry.get("target") or "")
        try:
            parent_ok = path.parent.is_dir()
        except OSError:
            parent_ok = False
        if parent_ok:
            try:
                if path.exists():
                    continue
            except OSError:
                continue
        else:
            # 原包所在文件夹整个没了：先确认盘符还在（排除移动硬盘/网络盘离线），
            # 并且结果目录确实也不存在，才敢判定这条记录过期。
            try:
                if not path.drive or not Path(path.drive + "\\").is_dir():
                    continue
            except OSError:
                continue
            try:
                if target and target.is_dir():
                    continue
            except OSError:
                continue
        if not entry.get("target"):
            state.pop(key, None)
        else:
            state[key] = {
                "version": STATE_VERSION,
                "archived": True,
                "target": entry["target"],
                "volumes": {},
                "summary": {},
            }
        changed = True
    # 瘦记录本身也可能越积越多，保留最近的若干条即可。
    archived = [(k, v) for k, v in state.items()
                if isinstance(v, dict) and v.get("archived")]
    if len(archived) > ARCHIVED_KEEP:
        def _mtime(item):
            try:
                return Path(item[1].get("target", "")).stat().st_mtime
            except OSError:
                return 0.0
        archived.sort(key=_mtime, reverse=True)
        for key, _ in archived[ARCHIVED_KEEP:]:
            target = state[key].get("target")
            if target and evicted is not None:
                evicted.append(target)
            state.pop(key, None)
        changed = True
    return changed


def append_targets(targets: list[str], log: RunLogger) -> None:
    """把瘦记录挤出的 target 追加到 targets.txt（每行一个）。
    写失败只警告不阻塞：它只是防重扫的第二份凭据，丢了等同旧行为。"""
    if not targets:
        return
    try:
        TARGETS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(TARGETS_FILE, "a", encoding="utf-8") as fh:
            fh.write("\n".join(targets) + "\n")
    except OSError as exc:
        log.line(f"targets.txt 写入失败（这些历史结果目录下次可能被重新扫描）：{exc}", "warn")


def load_extra_targets() -> tuple[list[str], str]:
    """读取 targets.txt，作为 state 瘦记录之外的防重扫名册。
    文件不存在 = 正常；读不出来/编码坏 = 降级为现有行为并给出警告。"""
    try:
        with open(TARGETS_FILE, encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh]
    except FileNotFoundError:
        return [], ""
    except (OSError, ValueError) as exc:
        return [], f"targets.txt 无法读取，已忽略（相关历史结果目录可能被重新扫描）：{exc}"
    out: list[str] = []
    seen: set[str] = set()
    for ln in lines:
        key = normcase(ln)
        if ln and key not in seen:
            seen.add(key)
            out.append(ln)
    return out, ""


TARGETS_COMPACT_MIN = 200      # 行数达到该值才考虑压实
TARGETS_COMPACT_RATIO = 2      # 行数 ≥ 去重后 × 该倍数才动手


def compact_targets(log: RunLogger) -> None:
    """targets.txt 只追加会积累重复行；重复足够多时原子重写去重后的内容。
    读不出/写失败都静默降级——它只是防重扫凭据，压实失败不影响任何判定。"""
    try:
        with open(TARGETS_FILE, encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh]
    except (OSError, ValueError):
        return
    seen: set[str] = set()
    uniq: list[str] = []
    for ln in lines:
        key = normcase(ln)
        if ln and key not in seen:
            seen.add(key)
            uniq.append(ln)
    if len(lines) < TARGETS_COMPACT_MIN or len(lines) < len(uniq) * TARGETS_COMPACT_RATIO:
        return
    tmp = TARGETS_FILE.with_suffix(".tmp")
    try:
        TARGETS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("\n".join(uniq) + ("\n" if uniq else ""))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, TARGETS_FILE)
        log.line(f"targets.txt 已压实：{len(lines)} 行 → {len(uniq)} 行。", "info")
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def acquire_run_lock():
    """同一时间只允许一个实例处理，避免 GUI 与命令行同时跑坏 state。"""
    try:
        import msvcrt
    except ImportError:  # 非 Windows 平台不做限制
        return None
    lock_path = STATE_FILE.with_suffix(".lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "a+b")
    except OSError:
        return None
    try:
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        fh.close()
        raise RuntimeError("已有另一个批量解压实例正在运行，请先关闭它。")
    return fh


def release_run_lock(fh) -> None:
    if not fh:
        return
    try:
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except (ImportError, OSError):
        pass
    try:
        fh.close()
    except OSError:
        pass


# ---------------------------------------------------------------- 日志

class Reporter:
    """进度汇报接口：GUI 与命令行各实现一份。

    P2-1：item_start 的 name 是任务身份（job_id，稳定不变），display 只是给人看的
    文本（可能带 [1/5] 序号）。进度事件一律用身份比对，绝不用显示文本。
    """

    def line(self, text: str, tag: str = "info") -> None:
        print(text)

    def item_start(self, name: str, display: str | None = None) -> None:
        pass

    def item_end(self, name: str, status: str, detail: str,
                 meta: dict | None = None) -> None:
        pass

    def jobs_found(self, total: int) -> None:
        pass

    def progress(self, name: str, percent: int) -> None:
        pass

    def done(self, summary: str, result: dict | None = None) -> None:
        self.line(summary)


def _cleanup_old_logs() -> None:
    """logs 目录只保留最近 LOG_KEEP 个 run_*.log（含即将新建的这一条）。
    删除失败静默忽略——日志清理永远不能影响解压本身。"""
    try:
        logs = sorted(LOG_DIR.glob("run_*.log"), key=lambda p: p.name)
    except OSError:
        return
    excess = len(logs) - (LOG_KEEP - 1)
    for old in logs[:max(0, excess)]:
        try:
            old.unlink()
        except OSError:
            pass


class RunLogger:
    """把 Reporter 的输出同步落盘到 logs\\run_*.log。"""

    def __init__(self, reporter: Reporter):
        self.reporter = reporter
        try:
            LOG_DIR.mkdir(exist_ok=True)
            _cleanup_old_logs()
            # 同一秒内可能创建多个日志（连跑两轮/双实例），加 4 位随机后缀防同名覆盖。
            self.path = LOG_DIR / (
                f"run_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}.log")
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(f"===== 运行开始 {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
        except OSError:
            self.path = None

    def line(self, text: str, tag: str = "info") -> None:
        self.reporter.line(text, tag)
        self._write(f"[{tag}] {text}")

    def item_start(self, name: str, display: str | None = None) -> None:
        self.reporter.item_start(name, display)
        self._write(f">>> 开始 {display if display is not None else name}")

    def item_end(self, name: str, status: str, detail: str,
                 meta: dict | None = None) -> None:
        self.reporter.item_end(name, status, detail, meta=meta)
        self._write(f"<<< [{status}] {name}：{detail}")

    def jobs_found(self, total: int) -> None:
        self.reporter.jobs_found(total)

    def progress(self, name: str, percent: int) -> None:
        self.reporter.progress(name, percent)

    def done(self, summary: str, result: dict | None = None) -> None:
        self.reporter.done(summary, result)
        self._write(summary)
        self._write(f"===== 运行结束 {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")

    def _write(self, text: str) -> None:
        if not self.path:
            return
        try:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(text + "\n")
        except OSError:
            pass


# ---------------------------------------------------------------- 安全校验

def _fingerprint(path: Path, *, stop_check=None) -> dict:
    digest = hashlib.sha256()
    st = path.stat()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            digest.update(block)
            # 大文件哈希可能持续很久，读块循环里周期性响应「停止」：
            # 触发时抛 InterruptedError（OSError 子类，调用方既有的 except 能接住）。
            if stop_check is not None and stop_check():
                raise InterruptedError("用户停止（指纹哈希已中断）")
    return {"size": st.st_size, "sha256": digest.hexdigest()}


def _stat_identity(p: Path) -> dict:
    """文件的「身份 + 内容版本」快照，用于缓存命中和删除前后复核。

    P2-2：只用 (size, mtime_ns) 判缓存会漏掉「同大小内容替换 + 回填旧 mtime」——
    攻击者/工具完全可以做到。因此把 ctime_ns、inode、设备号也纳入比较：
    替换文件必然改变 ctime/inode，回填 mtime 也无法抹掉。
    以字典返回，缺字段的旧缓存条目自然会被判为未命中（安全方向）。
    """
    st = p.stat()
    return {"size": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "ctime_ns": getattr(st, "st_ctime_ns", 0),
            "ino": getattr(st, "st_ino", 0),
            "dev": getattr(st, "st_dev", 0)}


def _cache_hit(ent: dict, ident: dict) -> bool:
    """缓存条目是否真的描述「此刻这个文件」。缺任一字段都算未命中。"""
    for field in ("size", "mtime_ns", "ctime_ns", "ino", "dev"):
        want = ent.get(field)
        if want is None or want != ident.get(field):
            return False
    return True


def snapshot_files(paths: list[Path], *, stop_check=None,
                   cache: dict | None = None, fast: bool = False) -> dict[str, dict]:
    """对一批原包卷算指纹。
    cache 非 None 时顺带回填 (size, mtime_ns, ctime_ns, ino, dev, sha256)。
    fast=True 时先查缓存：身份五元组全对得上才复用上次的 sha256（零读取）。
    调用方必须保证 fast=True 的场合绝不走到删除路径——删除路径一律全量。
    P2-2：快路只是性能优化，绝不构成「内容完整」的安全结论。"""
    out: dict[str, dict] = {}
    entries = cache["entries"] if cache is not None else None
    for p in paths:
        key = normcase(p)
        if fast and entries is not None:
            ent = entries.get(key)
            if ent:
                try:
                    ident = _stat_identity(p)
                except OSError:
                    ident = None
                if ident is not None and _cache_hit(ent, ident):
                    out[key] = {"size": ent["size"], "sha256": ent["sha256"]}
                    entries[key] = entries.pop(key)  # 命中即触碰，近似 LRU
                    continue
        info = _fingerprint(p, stop_check=stop_check)
        out[key] = info
        if entries is not None:
            try:
                ident = _stat_identity(p)
            except OSError:
                ident = None
            if ident is not None:
                entries[key] = {**ident, "sha256": info["sha256"]}
    return out


def tree_summary(root: Path, *, stop_check=None, cache: dict | None = None) -> dict:
    """整棵结果树的摘要：文件数、总字节、按相对路径排序后合并的 SHA-256。
    cache 非 None 时把每个文件的指纹回填进缓存，供下轮快路径零读取复用。
    P1-1：用 _safe_walk_files 递归，绝不跟随 Junction / 符号链接目录，
    否则链接目标里的文件会被算进结果摘要，删除模式下更危险。
    P1（复核）：root 自身是 reparse point 时 _safe_walk_files 返回空表，这里
    必须当作「无法确认结果完整性」失败，绝不去摘要外部目录。"""
    if _is_reparse_point(root):
        raise RuntimeError("结果根目录是链接/挂载点，拒绝计算摘要")
    files = _safe_walk_files(root, stop_check=stop_check)
    if not files:
        raise RuntimeError("解压结果为空或仅包含空目录，无法确认结果完整性")
    rows = []
    entries = cache["entries"] if cache is not None else None
    # lower 之后再加原样 tie-break：大小写敏感目录里仅大小写不同的文件名
    # 若只按 lower 排序，顺序会随文件系统枚举摆动，造成摘要假变化。
    for path in sorted(files, key=lambda x: (str(x.relative_to(root)).lower(),
                                             str(x.relative_to(root)))):
        # 每个文件哈希前先检查一次停止；文件本身可能很大，_fingerprint 内部还会按块检查
        if stop_check is not None and stop_check():
            raise InterruptedError("用户停止（结果校验已中断）")
        info = _fingerprint(path, stop_check=stop_check)
        rel = str(path.relative_to(root))
        rows.append((rel, info["size"], info["sha256"]))
        if entries is not None:
            try:
                ident = _stat_identity(path)
            except OSError:
                ident = None
            if ident is not None:
                entries[normcase(path)] = {**ident, "sha256": info["sha256"]}
    return _digest_summary(rows)


def tree_summary_cached(root: Path, cache: dict) -> dict | None:
    """E-1 快路径：整棵树每个文件的身份五元组都命中缓存时，
    直接用缓存里的 sha256 拼出整树摘要（零读取）。任一未命中返回 None，
    由调用方回落全量校验。仅限「不解压不删除」的跳过路径使用。

    P2-2：身份五元组包含 ctime/inode/dev，同大小同 mtime 的内容替换必然
    改变 ctime/inode，因此这条路不会被骗过；但它仍只是性能优化，
    绝不作为删除决策的安全依据（删除路径一律 fast=False 全量哈希）。
    P1（复核）：root 自身是 reparse point 时返回 None（不命中），由调用方回落
    全量校验——而全量校验的 tree_summary 同样会拒绝，最终判为结果不可信。"""
    if _is_reparse_point(root):
        return None
    try:
        files = _safe_walk_files(root)
    except (OSError, InterruptedError):
        return None
    if not files:
        return None
    entries = cache["entries"]
    rows = []
    for path in sorted(files, key=lambda x: (str(x.relative_to(root)).lower(),
                                             str(x.relative_to(root)))):
        key = normcase(path)
        ent = entries.get(key)
        if not isinstance(ent, dict):
            return None
        try:
            ident = _stat_identity(path)
        except OSError:
            return None
        if not _cache_hit(ent, ident):
            return None
        rows.append((str(path.relative_to(root)), ent["size"], ent["sha256"]))
        # 命中即触碰（move-to-end）：淘汰按插入序删最旧，不触碰的话
        # 常用条目反而先被挤出。近似 LRU，只影响淘汰顺序不影响判定。
        entries[key] = entries.pop(key)
    return _digest_summary(rows)


def snapshots_match(expected: dict, current: dict) -> bool:
    return expected == current


def tree_matches(prev: dict, *, stop_check=None, cache: dict | None = None,
                 fast: bool = False) -> bool:
    summary = prev.get("summary")
    if not isinstance(summary, dict) or not summary:
        return False
    target = Path(prev.get("target") or "")
    try:
        if not target.is_dir():
            return False
        # P1（复核）：历史 target 自身是链接/挂载点时，绝不能把外部目录当成自己的结果。
        if _is_reparse_point(target):
            return False
        if fast and cache is not None:
            quick = tree_summary_cached(target, cache)
            if quick is not None:
                if quick == summary:
                    return True
                # 缓存判定不一致时不下定论：可能只是缓存过期，回落全量复验
        return tree_summary(target, stop_check=stop_check, cache=cache) == summary
    except InterruptedError:
        raise  # 用户停止不是「结果不一致」，交由调用方按停止收尾
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def result_still_valid(prev: dict, *, stop_check=None, cache: dict | None = None,
                       fast: bool = False) -> bool:
    """历史记录是否还描述着一份完整的解压结果（只看格式版本和结果树摘要）。

    故意不比对卷集合：调用方需要区分「卷完全一致」和「卷变少了（上次删到一半）」，
    这两种情况的后续动作不同。
    """
    if prev.get("version") != STATE_VERSION:
        return False
    return tree_matches(prev, stop_check=stop_check, cache=cache, fast=fast)

def volumes_diverged(prev_volumes, current: dict[str, dict]) -> list[str]:
    """P2-5：当前仍存在的卷中，内容指纹已与历史记录不一致的名单。

    这些卷在「上次清理中断」之后被外部程序改动过。它们既不能再自动删除
    （删掉的就是别人正在改写的数据），也不能让任务每轮重复解压同一批卷，
    因此调用方应转成明确的人工处理状态。
    """
    if not isinstance(prev_volumes, dict):
        return []
    out: list[str] = []
    for key, cur in current.items():
        prev = prev_volumes.get(key)
        if prev is not None and cur != prev:
            out.append(Path(key).name)
    return out


def mark_pending_delete(state: dict, key: str, log: RunLogger) -> None:
    """记录「结果已确认、但原包没删完」，便于日志与排查时看出清理未收尾。"""
    entry = state.get(key)
    if not isinstance(entry, dict):
        return
    entry["pending_delete"] = True
    try:
        save_state(state)
    except OSError as exc:
        log.line(f"    清理进度记录失败（不影响结果，下次会重新校验）：{exc}", "warn")


def clear_pending_delete(state: dict, key: str, log: RunLogger) -> None:
    """清理收尾后去掉标记，避免脏元数据一直跟着记录走。"""
    entry = state.get(key)
    if not isinstance(entry, dict) or "pending_delete" not in entry:
        return
    entry.pop("pending_delete", None)
    try:
        save_state(state)
    except OSError as exc:
        log.line(f"    清理标记更新失败（不影响结果）：{exc}", "warn")


def mark_manual_delete(state: dict, key: str, log: RunLogger) -> None:
    """P2-5：标记「上次清理中途，剩余卷被外部改动过，已转人工处理」。

    这类卷绝不能再自动删除（删掉的就是别人正在改写的数据），也不能让任务
    每轮重复解压同一批卷，因此显式落一个状态供 GUI/用户看出需要人工介入。
    """
    entry = state.get(key)
    if not isinstance(entry, dict) or entry.get("manual_delete"):
        return
    entry["manual_delete"] = True
    try:
        save_state(state)
    except OSError as exc:
        log.line(f"    人工处理状态记录失败（不影响结果）：{exc}", "warn")


def clear_manual_delete(state: dict, key: str, log: RunLogger) -> None:
    """卷恢复一致或清理真正收尾后，去掉人工处理标记。"""
    entry = state.get(key)
    if not isinstance(entry, dict) or "manual_delete" not in entry:
        return
    entry.pop("manual_delete", None)
    try:
        save_state(state)
    except OSError as exc:
        log.line(f"    人工处理状态清除失败（不影响结果）：{exc}", "warn")


def compare_volumes(job: Job, original: dict[str, dict]) -> tuple[list[Path], list[str], list[str]]:
    """对比当前卷集合与快照：返回 (可删卷, 新增卷名, 已消失卷名)。

    P0-1：可删卷只取「扫描阶段显式纳入的卷」∩「此刻仍存在」/「连续链」，
    绝不用宽泛正则扫全目录——pack.7z.999 这类不连续的同基名普通文件
    永远不会出现在这里，也就永远不会被删除。

    新增/缺失用磁盘上的连续链判断：链上出现但快照没有的 = 新增（一律保留），
    快照有但链上已没有的 = 缺失。
    """
    current_paths = collect_volume_files(job)
    disk = _series_chain(job.parent, job.base, job.kind) \
        or [job.first_volume]
    current_keys = {normcase(p) for p in current_paths}
    disk_keys = {normcase(p) for p in disk}
    added = [p.name for p in disk if normcase(p) not in original]
    missing = [Path(k).name for k in original.keys() - disk_keys]
    return current_paths, added, missing


def surviving_volumes(prev_volumes: dict) -> list[Path]:
    """上次验证过的卷集合里，此刻仍在磁盘上的那些。

    用于「上次清理中断」的补删：这批卷的内容在上次已逐一验证，是可信来源，
    即便中间有缺口（.part2 已删）也不能因此丢掉后续的 .part3。
    """
    out: list[Path] = []
    for key in prev_volumes:
        p = Path(key)
        try:
            if p.is_file():
                out.append(p)
        except OSError:
            continue
    return out


# ---------------------------------------------------------------- 结果搬家重绑定（v4.1）

def scan_rebind_candidates(state: dict, search_root: Path, *,
                           max_depth: int = 3, stop_check=None,
                           log: RunLogger | None = None) -> list[dict]:
    """结果目录被用户搬走后，在 search_root 下按同名 + 整树摘要找回候选。

    只读不改 state。仅处理 version 当前、非 archived、summary 非空、
    且 target 已不存在的记录；同名但内容摘要不一致的文件夹绝不入选
    （宁可不绑定，也不把别人的文件夹认成结果）。
    max_depth 按目录层数计：search_root 本身为第 0 层，其直接子文件夹为第 1 层。
    P1（复核）：search_root 自身是 reparse point 时不扫描；候选子目录是 reparse
    point 也一律不作候选（否则会把链接目标当成「搬走的结果」）。
    """
    if _is_reparse_point(search_root):
        return []
    wanted: dict[str, list[tuple[str, dict]]] = {}
    for key, entry in state.items():
        if not isinstance(entry, dict) or entry.get("archived"):
            continue
        if entry.get("version") != STATE_VERSION:
            continue
        summary = entry.get("summary")
        target = entry.get("target") or ""
        if not isinstance(summary, dict) or not summary or not target:
            continue
        try:
            if Path(target).is_dir():
                continue  # 结果还在原地，不需要重绑定
        except OSError:
            continue
        wanted.setdefault(normcase(Path(target).name), []).append((key, entry))
    if not wanted:
        return []
    out: list[dict] = []
    matched: set[str] = set()
    pending = [(search_root, 0)]
    while pending:
        if stop_check is not None and stop_check():
            break
        d, depth = pending.pop()
        try:
            children = sorted(d.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or child.name.startswith(STAGING_PREFIX) \
                    or CONFLICT_PREFIX in child.name:
                continue
            if _is_reparse_point(child):
                continue  # 不跟随链接目录（可能指向用户别的盘）
            hits = wanted.get(normcase(child.name))
            if hits:
                try:
                    actual = tree_summary(child, stop_check=stop_check)
                except InterruptedError:
                    raise
                except (OSError, RuntimeError):
                    actual = None
                if actual is not None:
                    for key, entry in hits:
                        if key in matched:
                            continue
                        if actual == entry["summary"]:
                            matched.add(key)
                            out.append({"key": key, "name": child.name,
                                        "old_target": entry["target"],
                                        "new_target": str(child)})
                            if log:
                                log.line(f"    找到候选：{child}", "ok")
            if depth + 1 < max_depth:
                pending.append((child, depth + 1))
    return out


def apply_rebind(state: dict, moves: list[dict], log: RunLogger) -> int:
    """把确认过的候选写回 state（只改 target；volumes/summary 内容已验证一致，
    保持原样）。save_state 失败时告警并返回 0，绝不冒领成功。"""
    if not moves:
        return 0
    changed = 0
    for m in moves:
        entry = state.get(m["key"])
        if isinstance(entry, dict) and not entry.get("archived"):
            entry["target"] = m["new_target"]
            changed += 1
    if not changed:
        return 0
    try:
        save_state(state)
    except OSError as exc:
        log.line(f"重绑定保存失败（记录未生效，可重试）：{exc}", "warn")
        return 0
    return changed


# ---------------------------------------------------------------- 核心流程

def _normalize(staging: Path, parent: Path, base: str, *,
               auto_rename: bool = False) -> Path:
    """把暂存目录归位成最终结果：
    包内恰好一个顶层文件夹 → 移出（文件夹名 = 包内文件夹名）；
    否则 → 暂存目录整体改名为压缩包基础名。
    auto_rename=True 时同名冲突改用 名__2/名__3…（v4.2 可选策略，默认关闭）。"""
    entries = list(staging.iterdir())
    if not entries:
        raise RuntimeError("暂存目录为空")
    if len(entries) == 1 and entries[0].is_dir():
        inner = entries[0]
        target = parent / inner.name
        if target.exists():
            if not auto_rename:
                raise CollisionError(target.name)
            target = _unique_target(parent, inner.name)
        os.rename(inner, target)
        try:
            staging.rmdir()
        except OSError:
            shutil.rmtree(staging, ignore_errors=True)
        return target
    target = parent / base
    if target.exists():
        if not auto_rename:
            raise CollisionError(target.name)
        target = _unique_target(parent, base)
    os.rename(staging, target)
    return target


# ---------------------------------------------------------------- 句柄级删除（P2-7 彻底修复）
# 普通「先哈希、再 unlink」之间，别的进程可以把文件换掉（TOCTOU）。这里改用
# Win32 句柄：以「读 + 删除」权限打开、**只共享读**（拒绝别人再写/删除/替换），
# 从同一个句柄把内容读完算 SHA-256，再用 FileDispositionInfo 标记删除。
# 校验与删除作用于同一个文件对象，因此不存在「哈希过的文件」与「删掉的文件」
# 不是同一个的窗口。
#
# 退化策略：非 Windows、或进程没有相应权限（打开失败）时，明确回退到
# 「哈希 → 复核身份 → unlink」，并把残余窗口如实标在返回值里（不是静默降级）。

GENERIC_READ = 0x80000000
DELETE = 0x00010000
FILE_SHARE_READ = 0x00000001
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080
# 允许「目录(1) + 删除子项(0x40)」：卷是普通文件，但两者同时给最稳妥。
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
INVALID_HANDLE_VALUE = -1
FILE_DISPOSITION_INFO_CLASS = 4


class _FileDispositionInfo(ctypes.Structure):
    _fields_ = [("DeleteFile", ctypes.c_byte)]


class _Win32DeleteUnavailable(Exception):
    """句柄级删除不可用（非 Windows / 权限不足 / 非 NTFS 等），调用方回退普通路径。"""


def _kernel32():
    try:
        return ctypes.WinDLL("kernel32", use_last_error=True)
    except (AttributeError, OSError) as exc:
        raise _Win32DeleteUnavailable(str(exc)) from exc


def _win32_open_for_delete(path: Path):
    """以「读 + 删除、只共享读」打开文件，返回句柄（失败抛 _Win32DeleteUnavailable）。

    共享模式只给 FILE_SHARE_READ：其他进程无法同时拿到写/删除权限，因此
    「别人在我哈希期间把文件换掉」在句柄存活期内做不到。
    """
    k32 = _kernel32()
    create = k32.CreateFileW
    create.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                       ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                       ctypes.c_void_p]
    create.restype = ctypes.c_void_p
    flags = FILE_ATTRIBUTE_NORMAL | FILE_FLAG_BACKUP_SEMANTICS
    handle = create(str(path), GENERIC_READ | DELETE, FILE_SHARE_READ, None,
                    OPEN_EXISTING, flags, None)
    # ctypes 把 INVALID_HANDLE_VALUE(-1) 还原成一个很大的无符号整数。
    if handle is None or handle == ctypes.c_void_p(INVALID_HANDLE_VALUE).value:
        raise _Win32DeleteUnavailable(
            f"CreateFileW 失败（Windows 错误 {ctypes.get_last_error()}）")
    return handle


def _win32_hash_handle(handle: int, stop_check=None) -> int:
    """从已打开的句柄读完整内容算 SHA-256，返回摘要长度；不动文件指针语义。"""
    k32 = _kernel32()
    read = k32.ReadFile
    read.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                     ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
    read.restype = ctypes.c_int
    digest = hashlib.sha256()
    buf = ctypes.create_string_buffer(1024 * 1024)
    total = 0
    while True:
        got = ctypes.c_uint32(0)
        if not read(handle, buf, len(buf), ctypes.byref(got), None):
            raise _Win32DeleteUnavailable(
                f"ReadFile 失败（Windows 错误 {ctypes.get_last_error()}）")
        if got.value == 0:
            break
        digest.update(buf.raw[:got.value])
        total += got.value
        if stop_check is not None and stop_check():
            raise InterruptedError("用户停止（指纹哈希已中断）")
    return total, digest.hexdigest()


def _win32_mark_delete(handle: int) -> None:
    """对已打开句柄标记「关闭即删除」（FileDispositionInfo，Win10 1903+ 可靠）。"""
    k32 = _kernel32()
    set_info = k32.SetFileInformationByHandle
    set_info.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                         ctypes.c_uint32]
    set_info.restype = ctypes.c_int
    info = _FileDispositionInfo(1)
    if not set_info(handle, FILE_DISPOSITION_INFO_CLASS,
                    ctypes.byref(info), ctypes.sizeof(info)):
        raise _Win32DeleteUnavailable(
            f"SetFileInformationByHandle 失败（Windows 错误 {ctypes.get_last_error()}）")


def _win32_close_handle(handle: int) -> None:
    try:
        _kernel32().CloseHandle(ctypes.c_void_p(handle))
    except (AttributeError, OSError):
        pass


def _can_use_win32_delete() -> bool:
    """是否值得尝试句柄级删除：仅 Windows。"""
    return os.name == "nt"


def _delete_verified_handle(path: Path, want: dict, *, stop_check=None) -> str:
    """在同一句柄内完成「读取校验 + 标记删除」。

    返回 "deleted"（已删）、"changed"（内容与期望不符，未删）、
    或抛 _Win32DeleteUnavailable（该回退普通路径）。
    """
    handle = _win32_open_for_delete(path)
    try:
        size, sha = _win32_hash_handle(handle, stop_check=stop_check)
        current = {"size": size, "sha256": sha}
        if not snapshots_match(want, current):
            return "changed"
        _win32_mark_delete(handle)
        return "deleted"
    finally:
        _win32_close_handle(handle)


def _native_unlink(p: Path) -> None:
    """普通路径的删除基元。

    单独抽成函数有两个理由：
      1) 测试需要模拟「文件被占用、删不掉」——注入点收在这里一处，
         不必再假定实现一定走 Path.unlink；
      2) 回退路径与句柄路径并存时，删除动作只保留一个可审计入口。
    """
    p.unlink()


def _remove_tree(path: Path) -> None:
    """删整棵树；只读文件先去只读位再重试。
    onerror 在 3.12 已弃用、3.14 移除，优先用 onexc（回调直接收到异常实例）；
    老版本 Python 没有 onexc 参数，捕获 TypeError 回退 onerror。"""
    def _on_exc(func, target, exc):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            raise exc

    def _on_error(func, target, exc_info):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            raise exc_info[1]

    try:
        shutil.rmtree(path, onexc=_on_exc)
    except TypeError:
        shutil.rmtree(path, onerror=_on_error)


def _delete_volumes(job: Job, paths: list[Path], expected: dict[str, dict],
                    *, strict_volumes: bool = True):
    """删除前逐个复核内容指纹；只读文件会先去掉只读属性再重试。

    strict_volumes=True：paths 必须同时是本任务显式卷集合的成员（全新解压/直删）；
    strict_volumes=False：paths 来自「上次已逐一验证过的卷快照」（补删中断的清理），
      此时中间卷可能已删、只剩后续卷，不能再拿本次扫描的卷集合卡它。

    返回 (ok, fail, errs, changed)：changed=True 表示发现有卷在「本任务认领之后」
    被外部改动过——这种卷绝不能再自动删除，调用方应转成人工处理状态。

    P2-7（彻底修复）：Windows 上优先走句柄级删除——以「读 + 删除、只共享读」打开
    文件，从同一句柄读完算 SHA-256，再用 FileDispositionInfo 标记删除。校验与删除
    作用于同一文件对象，不存在「哈希过的」与「删掉的」不是同一个的窗口。
    打开失败（权限/NTFS 特性）时明确回退到「哈希 → 复核身份 → unlink」，该回退
    路径仍有极短残余窗口，但不再是默认路径。
    """
    ok = fail = 0
    changed = False
    errs: list[str] = []
    allowed = None
    if strict_volumes and job.volumes is not None:
        allowed = {normcase(p) for p in job.volumes}
    for p in paths:
        # 删除边界：绝不删除用户选定扫描根目录之外的文件（中间有链接/路径异常时）。
        if job.root is not None:
            try:
                in_root = _below(job.root, p) or normcase(job.root.resolve()) \
                    == normcase(p.resolve())
            except OSError:
                in_root = False
            if not in_root:
                fail += 1
                changed = True
                errs.append(f"{p.name}（不在扫描根目录内，拒绝删除）")
                break
        want = expected.get(normcase(p))
        if want is None:
            fail += 1
            errs.append(f"{p.name}（不在已验证清单中）")
            break
        if allowed is not None and normcase(p) not in allowed:
            fail += 1
            errs.append(f"{p.name}（不在本次任务识别并验证的卷集合中）")
            break
        # 哈希前的文件身份；哈希后再次取身份，两者必须完全一致才允许 unlink。
        try:
            before = _stat_identity(p)
        except OSError as exc:
            fail += 1
            errs.append(f"{p.name}（{exc}）")
            break
        try:
            actual = _fingerprint(p)
        except OSError as exc:
            fail += 1
            errs.append(f"{p.name}（{exc}）")
            break
        try:
            after = _stat_identity(p)
        except OSError as exc:
            fail += 1
            changed = True
            errs.append(f"{p.name}（{exc}）")
            break
        if before != after:
            fail += 1
            changed = True
            errs.append(f"{p.name}（读取期间被外部改动，未删除）")
            break
        if not snapshots_match(want, actual):
            fail += 1
            changed = True
            errs.append(f"{p.name}（文件已变化，未删除）")
            break
        deleted = False
        last_error = ""
        # 优先：句柄级「读校验 + 标记删除」——校验与删除作用于同一个文件对象，
        # 从根上消除「哈希后到 unlink 前被替换」的窗口。
        if _can_use_win32_delete():
            try:
                outcome = _delete_verified_handle(p, want, stop_check=None)
            except _Win32DeleteUnavailable:
                outcome = "fallback"
            except InterruptedError:
                raise
            except OSError as exc:
                outcome = "fallback"
                last_error = str(exc)
            if outcome == "deleted":
                ok += 1
                continue
            if outcome == "changed":
                fail += 1
                changed = True
                errs.append(f"{p.name}（句柄校验发现内容已变，未删除）")
                break
            # fallback：走下面的普通路径（已复核身份，仍保留极短残余窗口）。
        for attempt in range(2):
            try:
                _native_unlink(p)
                deleted = True
                break
            except OSError as exc:
                last_error = str(exc)
                if attempt == 0:
                    try:
                        os.chmod(p, stat.S_IWRITE)
                    except OSError:
                        pass
                    time.sleep(0.5)  # 可能被杀毒软件短暂占用，重试一次
        if deleted:
            ok += 1
        else:
            fail += 1
            errs.append(f"{p.name}（{last_error}）")
            # 停止后续删除，尤其要保住首卷，下轮才能再次扫描该分卷集。
            break
    return ok, fail, "；".join(errs), changed


def _cleanup_empty_parent(job: Job, log: RunLogger, clean_boxes: bool = False) -> None:
    """删除原包后，若其所在子文件夹已空（只是个包装箱），把它删掉。

    默认规则（保守）：单包不适用——单包所在的子文件夹是用户的分类目录，不是包装箱；
    指定了输出目录时也不适用——结果没落在包装箱外面，删掉等于毁掉用户的分类目录。
    勾选「清理空包装箱」后放开这两条：只要原包删完文件夹确实空了就删——
    rmdir 对非空文件夹天然失败，绝不会碰到还有东西的文件夹。
    扫描根目录本身永远保留：那是用户继续接收下载的地方。
    """
    if job.parent == job.result_parent:
        return  # 结果就落在这个文件夹里（单包原地解压），它不是包装箱
    if _is_reparse_point(job.parent):
        return  # 链接/挂载目录绝不 rmdir（会把链接点之外的东西误判成空箱）
    if clean_boxes:
        if job.root is not None and normcase(job.parent) == normcase(job.root):
            return  # 压缩包散落在扫描根目录：根目录永远保留
    else:
        if job.kind == "single":
            return
        if job.parent.parent != job.result_parent:
            # 结果没有落到包装箱的上一层（用户指定了别的输出目录），保留原文件夹。
            return
    try:
        job.parent.rmdir()
    except OSError:
        return  # 子文件夹里还有其他文件，保留不动
    log.line(f"    空子文件夹已清理：{job.parent.name}")


def process_job(job: Job, password: str, delete: bool, stop_check, log: RunLogger,
                sevenzip: str, state: dict, *,
                progress=None, clean_boxes: bool = False,
                hashcache: dict | None = None,
                conflict_rename: bool = False) -> str:
    name = job.base
    t0 = time.time()
    result_target = ""  # 已知的结果目录（缓存命中或本次归位），供 GUI「打开位置」

    def finish(status: str, detail: str, *, benign: bool = False) -> str:
        # retriable：真失败（skip 且非良性）或 partial 才进 GUI 的「重试失败项」；
        # 良性跳过 = 缓存命中/空目录包/用户停止等「无需处理」的 skip。
        meta = {"retriable": status == "partial" or (status == "skip" and not benign),
                "archive": str(job.first_volume),
                "target": result_target}
        log.item_end(name, status, f"{detail}（用时 {time.time() - t0:.1f} 秒）",
                     meta=meta)
        return status

    def on_progress(pct: int) -> None:
        # P2-1：进度事件用稳定的 job_id 作身份，绝不用带序号的显示文本
        # （GUI 若按显示文本严格比较，永远对不上，百分比就永远不显示）。
        if progress:
            progress(job.job_id, pct)

    # 0) 只有原包和解压结果的完整指纹均未变化，才允许复用历史结果。
    key = normcase(job.first_volume)
    try:
        volume_paths = collect_volume_files(job)
        # E-1：删除模式一律全量指纹（缓存直删/补删绝不走快路径）；
        # 演练模式本轮绝不删除，允许 (size, mtime_ns) 快路径。回填两种模式都做。
        volume_snapshot = snapshot_files(volume_paths, stop_check=stop_check,
                                         cache=hashcache, fast=not delete)
    except InterruptedError:
        return finish("skip", "用户停止（指纹校验已中断，原包保留）", benign=True)
    except (OSError, RuntimeError) as exc:
        return finish("skip", f"无法读取或校验压缩包：{exc}")
    cur_size = volume_snapshot.get(key, {}).get("size", 0)
    prev = state.get(key)
    if not isinstance(prev, dict):
        prev = None
    prev_stale = False
    # P1（复核）：历史结果位置若已被替换成链接/挂载点（reparse point），说明
    # 这份「结果」不再是本程序当初验证过的目录。此时一律禁止自动删除原包：
    # 结果不可信，删除就可能是拿外部目录冒充完整结果换掉用户的压缩包。
    result_hijacked = False
    if prev:
        result_target = prev.get("target") or ""
        if result_target:
            try:
                result_hijacked = _is_reparse_point(Path(result_target))
            except OSError:
                result_hijacked = False
        if result_hijacked:
            log.line("    历史结果目录已变成链接/挂载点（reparse point），"
                     "无法确认仍是原来的解压结果；本次不自动删除原包，请人工确认。",
                     "warn")
        if (prev.get("version") == STATE_VERSION and prev.get("empty")
                and prev.get("volumes") == volume_snapshot):
            return finish("skip", "压缩包内没有可解出的文件（只有空目录），已跳过",
                          benign=True)
        try:
            result_ok = result_still_valid(prev, stop_check=stop_check,
                                           cache=hashcache, fast=not delete)
        except InterruptedError:
            return finish("skip", "用户停止（结果校验已中断，原包保留）", benign=True)
        prev_stale = not result_ok
        # P2-5：上次清理中断，且仍在场的某个卷已被外部改动（ctime/inode/内容变了）。
        # 这种卷既不能再自动删除，也不该每轮重复解压、重复冲突——直接转人工处理。
        if prev.get("pending_delete"):
            diverged_pending = volumes_diverged(prev.get("volumes") or {},
                                                volume_snapshot)
            if diverged_pending:
                mark_manual_delete(state, key, log)
                log.line("    上次清理未完成，且剩余卷已被外部改动（如续传/重新下载）；"
                         "本次不再自动删除，请人工确认后再处理。", "warn")
                return finish("partial", "上次清理中断后原卷被外部改动，已转人工处理："
                              + "；".join(diverged_pending))
        if result_ok and prev.get("volumes") == volume_snapshot:
            if delete:
                try:
                    current, added, missing = compare_volumes(job, volume_snapshot)
                except (OSError, RuntimeError) as exc:
                    return finish("skip", f"无法读取原包列表：{exc}")
                if added or missing:
                    return finish("partial", "历史结果完整，但原包集合已变化；为避免误删，本次未清理："
                                  + "；".join(added + missing))
                _ok, fail, errs, diverged = _delete_volumes(job, current, volume_snapshot)
                if fail:
                    if diverged:
                        mark_manual_delete(state, key, log)
                        return finish("partial", f"原包在清理期间被外部改动，已转人工处理"
                                                f"（{fail} 个未删）：{errs}")
                    mark_pending_delete(state, key, log)
                    return finish("partial", f"历史结果校验通过；删除原包失败 {fail} 个：{errs}")
                clear_pending_delete(state, key, log)
                clear_manual_delete(state, key, log)
                _cleanup_empty_parent(job, log, clean_boxes)
                return finish("ok", "历史结果与原包校验通过，本次删除原包完成")
            return finish("skip", "此前已完整校验并解压过，本次跳过（原包保留）",
                          benign=True)
        shrunk_paths = isinstance(prev.get("volumes"), dict) and prev.get("volumes") \
            and len(volume_snapshot) < len(prev["volumes"]) \
            and set(volume_snapshot) <= set(prev["volumes"])
        if result_ok and shrunk_paths:
            # 上一轮删到一半失败：结果仍完整，剩余卷是原先那批的子集，继续清理即可。
            # P2-5：先查「剩余卷是否被外部改动」——改过的卷绝不能再自动删除，
            # 也不能让任务每轮重复解压同一批卷，必须转成明确的人工处理状态。
            diverged_here = volumes_diverged(prev.get("volumes"), volume_snapshot)
            if diverged_here:
                mark_manual_delete(state, key, log)
                log.line("    上次清理未完成，且剩余卷已被外部改动（如续传/重新下载）；"
                         "本次不再自动删除，请人工确认后再处理。", "warn")
                return finish("partial", "上次清理中断后原卷被外部改动，已转人工处理："
                              + "；".join(diverged_here))
            if not delete:
                return finish("skip", f"结果完整；上次清理已删掉部分原卷，还剩 {len(volume_paths)} 个"
                                      "（未开启删除，原包保留）", benign=True)
            try:
                current, added, _ = compare_volumes(job, volume_snapshot)
            except (OSError, RuntimeError) as exc:
                return finish("skip", f"无法读取原包列表：{exc}")
            if added:
                return finish("partial", "上次清理未完成，且原包又出现新文件；为避免误删，本次未清理："
                              + "；".join(added))
            # 可信来源是上次验证过的卷集合（此刻仍存在的那批），而不是重新猜整条链：
            # 中间有缺口（如 .part2 已删）也不能丢掉后续的 .part3。
            # 验证基准同样取「上次快照里这批存活卷」的指纹，逐字节复核后才删。
            survivors = surviving_volumes(prev["volumes"])
            prev_by_key = prev["volumes"]
            expected_survivors = {normcase(p): prev_by_key[normcase(p)]
                                  for p in survivors
                                  if normcase(p) in prev_by_key}
            _ok, fail, errs, diverged = _delete_volumes(
                job, survivors, expected_survivors, strict_volumes=False)
            if fail:
                if diverged:
                    mark_manual_delete(state, key, log)
                    return finish("partial", f"上次未完成的清理中，原卷被外部改动，已转人工处理"
                                            f"（{fail} 个未删）：{errs}")
                mark_pending_delete(state, key, log)
                return finish("partial", f"上次未完成的清理仍未成功 {fail} 个：{errs}")
            clear_pending_delete(state, key, log)
            clear_manual_delete(state, key, log)
            _cleanup_empty_parent(job, log, clean_boxes)
            return finish("ok", "上次未完成的原包清理已补做完成")
        log.line("    历史记录已过期或结果校验不一致，将重新测试并解压。", "warn")

    if stop_check():
        return finish("skip", "用户停止", benign=True)

    # 1) 预测试：不写盘即可验证密码与完整性
    rc, out = run_7z(sevenzip, ["t", "-y", f"-p{password}", str(job.first_volume)],
                     stop_check=stop_check)
    if rc == -3:
        return finish("skip", "用户停止（预测试已中断，原包保留）", benign=True)
    if rc != 0:
        return finish("skip", f"预测试未通过，原包保留：{classify_error(out)}")
    if stop_check():
        return finish("skip", "用户停止（预测试已通过，未解压）", benign=True)

    # 2) 清单：拿到解压总量，并按包内顶层结构预判落位
    total, tops, entries = probe_entries(sevenzip, password, job.first_volume,
                                         stop_check=stop_check)
    if stop_check():
        return finish("skip", "用户停止（清单读取已中断，原包保留）", benign=True)
    probed = bool(entries)
    if not probed:
        # #8：清单拿不到时冲突预判/长路径/可疑路径三道预检都会被跳过，
        # 必须留下告警而不是静默降级（删除闸门不受影响，仍走全量校验）。
        log.line("    无法读取包内清单（l -slt 失败或为空），本轮跳过冲突预判、"
                 "长路径与可疑路径预检；解压与删除仍按完整校验执行。", "warn")
    if total <= 0:
        vbytes = sum(item["size"] for item in volume_snapshot.values())
        total = vbytes * 4

    # 3) 冲突预判：目标已存在时根本不解压，避免每轮复制一整份结果。
    #    开了自动改名则例外：历史结果仍完整时绝不重复解压（防每轮堆副本），
    #    只有全新任务或历史已失效才允许改名解压。
    if probed:
        predicted = predict_target(job.result_parent, job.base, tops)
        if predicted.exists():
            # 开了自动改名也不能动「就是历史记录本身」的那份结果：
            # 重下/改动的包必须走冲突保护，绝不悄悄改名再解一份、更不删原包。
            prev_target = normcase(prev.get("target") or "") if prev else ""
            if conflict_rename and normcase(predicted) != prev_target:
                renamed = _unique_target(job.result_parent, predicted.name)
                log.line(f"    目标同名，按设置自动改名为「{renamed.name}」继续解压。",
                         "warn")
            else:
                msg = (f"目标已存在同名文件夹「{predicted.name}」，本次未解压（原包保留）；"
                       "请先确认或移走该文件夹")
                if prev_stale:
                    # 有历史记录却校验不过：结果很可能被人工改动过，提醒用户别当成全新冲突
                    msg += "（历史结果校验不一致，可能已被改动）"
                return finish("skip", msg)

    # 3b) 长路径预检：系统未开启长路径支持时，超长条目会让 7z 解到一半才报错
    if probed and not long_paths_enabled():
        longest = longest_relative_path(entries)
        projected = len(str(job.result_parent / longest))
        if projected > MAX_PATH_SAFE:
            return finish("skip", f"包内路径过长（预计 {projected} 字符，超过 "
                                  f"{MAX_PATH_SAFE}），系统未开启长路径支持；原包保留，"
                                  "请开启长路径支持或换更短的落位目录")

    # 3c) 清单条目路径预校验：盘符/UNC/.. 的条目会写出解压目标之外，
    #     解压前就拒绝（纵深防御，不依赖 7z 自身的行为）
    if probed:
        suspicious = [e.get("Path", "") for e in entries
                      if _unsafe_entry_path(e.get("Path", ""))]
        if suspicious:
            return finish("skip",
                          f"清单中发现可疑路径（如 {'；'.join(suspicious[:3])}），"
                          "为避免写出解压目标之外，本次拒绝解压（原包保留）")

    # 4) 空间检查：解压期间原包与解压结果并存
    free = shutil.disk_usage(str(job.result_parent)).free
    need = total + SPACE_MARGIN
    if free < need:
        return finish("skip",
                      f"磁盘空间不足：预计需 {need / 2**30:.2f}GB，可用 {free / 2**30:.2f}GB")
    log.line(f"    预测试通过；预计解压 {total / 2**20:.0f}MB，剩余空间 {free / 2**30:.2f}GB")

    # 5) 每次使用唯一目录；旧暂存结果保留供人工处理，绝不自动清空。
    try:
        staging = Path(tempfile.mkdtemp(
            prefix=f"{STAGING_PREFIX}{job.base}_", dir=job.result_parent))
    except OSError as exc:
        return finish("skip", f"无法创建独立暂存目录：{exc}")

    # 6) 解压（RAR 逐文件 CRC 校验，退出码 0 = 全部完好）
    rc, out = run_7z(sevenzip, ["x", "-y", "-bsp1", f"-p{password}",
                                f"-o{staging}", str(job.first_volume)],
                     stop_check=stop_check, on_progress=on_progress)
    if rc == -3:
        try:
            _remove_tree(staging)
        except OSError as exc:
            return finish("skip", f"用户停止；中断的暂存目录清理失败，请人工处理：{staging}（{exc}）")
        return finish("skip", "用户停止（解压已中断，原包保留）", benign=True)
    staged_files = [p for p in staging.rglob("*") if p.is_file()] if staging.is_dir() else []
    if rc != 0:
        reason = classify_error(out)
        try:
            _remove_tree(staging)
        except OSError as exc:
            reason += f"；不完整暂存目录清理失败，请人工处理：{staging}（{exc}）"
        return finish("skip", f"解压未成功，原包保留：{reason}")
    if not staged_files:
        # 只有空目录：不算成功（无法证明内容完整），但记下来，避免每轮重复解压。
        state[key] = {
            "version": STATE_VERSION,
            "size": cur_size,
            "empty": True,
            "target": "",
            "volumes": volume_snapshot,
            "summary": {},
        }
        try:
            save_state(state)
        except OSError:
            state.pop(key, None)
        try:
            _remove_tree(staging)
        except OSError as exc:
            return finish("skip", f"包内没有文件（只有空目录），原包保留；暂存清理失败：{staging}（{exc}）")
        return finish("skip", "包内没有可解出的文件（只有空目录），原包保留", benign=True)

    # 6b) 清单交叉核对（v4.2，仅告警不阻断）：解出的文件数/总字节与清单
    #     对不上时留下警告，供人工留意；删除闸门仍以 rc==0 + 指纹校验为准。
    if probed:
        want_files = sum(1 for e in entries
                         if not e.get("Attributes", "").upper().startswith("D"))
        got_bytes = 0
        for p in staged_files:
            try:
                got_bytes += p.stat().st_size
            except OSError:
                got_bytes = -1  # 读不到大小就不比字节，只比文件数
                break
        if len(staged_files) != want_files or (got_bytes >= 0 and got_bytes != total):
            log.line(f"    清单交叉核对不一致：清单 {want_files} 个文件/{total} 字节，"
                     f"实解 {len(staged_files)} 个/{got_bytes} 字节。"
                     "解压退出码为 0，仍按正常流程校验，请留意结果。", "warn")

    # 7) 归位
    try:
        target = _normalize(staging, job.result_parent, job.base,
                            auto_rename=conflict_rename)
        result_target = str(target)
    except CollisionError as exc:
        stamp = time.strftime("%H%M%S")
        keep = job.result_parent / f"{job.base}{CONFLICT_PREFIX}{stamp}_{uuid.uuid4().hex[:6]}"
        try:
            os.rename(staging, keep)
        except OSError:
            keep = staging
        return finish("skip", f"目标已存在同名文件夹「{exc}」，解压结果保留在：{keep}")
    except Exception as exc:  # 归位失败：保留暂存结果供人工处理
        return finish("skip", f"归位失败，原包保留，解压结果在暂存目录：{staging}（{exc}）")
    try:
        summary = tree_summary(target, stop_check=stop_check, cache=hashcache)
    except InterruptedError:
        return finish("skip", "用户停止（结果校验已中断，解压结果保留，原包保留）",
                      benign=True)
    except (OSError, RuntimeError) as exc:
        return finish("skip", f"已归位但无法校验结果，原包保留：{target}（{exc}）")
    state[key] = {
        "version": STATE_VERSION,
        "size": cur_size,
        "target": str(target),
        "volumes": volume_snapshot,
        "summary": summary,
    }
    try:
        save_state(state)
    except OSError as exc:
        state.pop(key, None)
        return finish("skip", f"已解压到「{target.name}」，但状态保存失败，原包保留：{exc}")

    # 8) 只删除本次测试且此刻仍未变化的原卷；新增卷一律保留。
    if stop_check():
        return finish("ok", f"已解压到「{target.name}」；收到停止指令，本次未删除原包")
    if delete:
        if result_hijacked:
            # 历史结果位置已被链接劫持：即便重新解压成功，也不拿「旧记录对应的
            # 位置」当作可信依据去删原包。原包保留，交人工确认后再处理。
            return finish("ok", f"已解压到「{target.name}」；历史结果目录是链接/挂载点，"
                               "为安全起见本次未删除原包")
        try:
            current, added, missing = compare_volumes(job, volume_snapshot)
        except (OSError, RuntimeError) as exc:
            return finish("partial", f"已解压到「{target.name}」；无法读取原包列表，未清理：{exc}")
        if added or missing:
            return finish("partial", f"已解压到「{target.name}」；原包发生新增、缺失或变化，为避免误删，整套原卷均未清理："
                          + "；".join(added + missing))
        _ok, fail, errs, diverged = _delete_volumes(job, current, volume_snapshot)
        if fail:
            if diverged:
                mark_manual_delete(state, key, log)
                return finish("partial", f"已解压到「{target.name}」；原包在删除期间被外部改动，"
                                        f"已转人工处理（{fail} 个未删）：{errs}")
            mark_pending_delete(state, key, log)
            return finish("partial", f"已解压到「{target.name}」；但 {fail} 个原包删除失败：{errs}")
        clear_pending_delete(state, key, log)
        clear_manual_delete(state, key, log)
        _cleanup_empty_parent(job, log, clean_boxes)
        return finish("ok", f"已解压到「{target.name}」，原包已删除")
    return finish("ok", f"已解压到「{target.name}」（演练模式，原包保留）")


def _dry_scan(inputs, reporter, *, only=None, output_dir=None,
              extra_formats=False) -> dict:
    """P3-5：dry_run 专用纯只读扫描：不落日志、不取锁、不改 state/cache。"""
    try:
        state = _load_state_readonly()
        skip_dirs = {normcase(v.get("target", "")) for v in state.values()
                     if isinstance(v, dict) and v.get("target")}
    except (OSError, ValueError):
        skip_dirs = set()
    jobs, notices = scan_roots(inputs, set(skip_dirs), output_dir, extra_formats)
    if only:
        jobs = [j for j in jobs if only.lower() in j.base.lower()]
    for n in notices:
        reporter.line(n, "warn")
    for j in jobs:
        reporter.line(f"    [{j.kind}] {j.first_volume}")
    result = {"ok": 0, "skip": len(jobs), "partial": 0,
              "stopped": False, "outcome": "finished"}
    reporter.done(f"扫描完成（演练中的演练，未做任何操作）：{len(jobs)} 个任务。", result)
    return result


def _load_state_readonly() -> dict:
    """P3-5：演练（dry_run）专用只读读取：读不出来就返回空表，绝不备份、不挪动、
    不清空任何历史——dry_run 只该「看」，不该对用户状态做任何改动。"""
    try:
        with open(STATE_FILE, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def run_scan(inputs: list[Path], password: str, delete: bool, stop_check,
             reporter: Reporter, *, dry_run: bool = False,
             only: str | None = None, limit: int = 0,
             output_dir: Path | None = None,
             clean_boxes: bool = False,
             only_paths: list[str] | None = None,
             extra_formats: bool = False,
             conflict_rename: bool = False,
             sevenzip_path: str = "") -> dict:
    # P3-5：dry_run 必须是「纯只读」——连 RunLogger 的日志落盘都不该发生。
    # 因此把它放在无任何盘面写入的最前面（仅读 state，绝不备份/清空/取锁）。
    if dry_run:
        return _dry_scan(inputs, reporter, only=only,
                         output_dir=output_dir, extra_formats=extra_formats)

    log = RunLogger(reporter)
    t0 = time.time()

    # 自带 7-Zip：首次运行把内嵌的 7z.exe/7z.dll 释放到运行目录（仅 exe 版会动作）。
    # 用户显式指定了 7z 路径时不去释放，尊重用户选择。
    if not sevenzip_path:
        ensure_bundled_7z()
    sevenzip = find_7z(sevenzip_path)
    if not sevenzip:
        result = {"ok": 0, "skip": 0, "partial": 0, "stopped": False, "outcome": "failed"}
        if sevenzip_path:
            log.line(f"自定义 7z 路径不存在或不是文件：{sevenzip_path}", "err")
            log.done("启动失败：自定义 7z 路径无效。", result)
        else:
            log.line("未找到 7-Zip（7z.exe）。自带的 7-Zip 释放失败，"
                     "请手动指定「7z 路径」或安装 7-Zip 后重试。", "err")
            log.done("启动失败：未找到 7-Zip。", result)
        return result

    try:
        lock = acquire_run_lock()
    except RuntimeError as exc:
        result = {"ok": 0, "skip": 0, "partial": 0, "stopped": False, "outcome": "failed"}
        log.line(str(exc), "err")
        log.done(f"启动失败：{exc}", result)
        return result

    cache: dict | None = None  # E-1 指纹缓存；finally 里统一落盘
    try:
        log.line(f"解压引擎：{sevenzip}")
        log.line(f"模式：{'演练（只解压不删除）' if not delete else '解压成功后自动删除原包'}")
        if clean_boxes and delete:
            log.line("包装箱清理：原包删除后，已空了的下载子文件夹会一并删除。")
        if extra_formats:
            log.line("扩展格式：zip / 7z / 001 / z01 分卷一并处理（与 RAR 同一套校验闸门）。")
        if conflict_rename:
            log.line("冲突策略：目标同名时自动改名为 名__2/名__3…（历史结果仍完整时仍跳过）。")

        if output_dir is not None:
            try:
                output_dir = output_dir.resolve()
            except OSError:
                pass
            try:
                output_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                result = {"ok": 0, "skip": 0, "partial": 0, "stopped": False, "outcome": "failed"}
                log.line(f"无法创建输出文件夹 {output_dir}：{exc}", "err")
                log.done(f"启动失败：无法创建输出文件夹。", result)
                return result
            if not output_dir.is_dir():
                result = {"ok": 0, "skip": 0, "partial": 0, "stopped": False, "outcome": "failed"}
                log.line(f"输出位置不是文件夹：{output_dir}", "err")
                log.done("启动失败：输出位置无效。", result)
                return result
            log.line(f"输出位置：{output_dir}（所有解压结果统一放到这里）")

        try:
            state = load_state()
        except RuntimeError as exc:
            # G-4：state 读不出来时宁可整轮空跑，也绝不拿空表继续（会覆盖全部历史）
            result = {"ok": 0, "skip": 0, "partial": 0, "stopped": False, "outcome": "failed"}
            log.line(str(exc), "err")
            log.done(f"启动失败：{exc}", result)
            return result
        # 两个整理动作必须都执行：写成 `prune() or migrate()` 会在 prune 有改动时
        # 短路掉 migrate，让同轮里的 v2 记录错过升级、白白丢掉一次缓存命中。
        evicted: list[str] = []
        pruned = prune_state(state, evicted)
        migrated = migrate_state(state)
        if pruned or migrated:
            try:
                save_state(state)
            except OSError as exc:
                log.line(f"历史记录整理失败（不影响本次运行）：{exc}", "warn")
        if evicted:
            append_targets(evicted, log)
        skip_dirs = {normcase(v.get("target", "")) for v in state.values()
                     if isinstance(v, dict) and v.get("target")}
        extra_targets, targets_warn = load_extra_targets()
        if targets_warn:
            log.line(targets_warn, "warn")
        else:
            compact_targets(log)  # 重复行够多时顺手压实（失败静默）
        skip_dirs.update(normcase(p) for p in extra_targets)

        # E-1：指纹缓存侧车。每 HASHCACHE_FULL_EVERY 轮强制一次全量复验：
        # 清空缓存＝本轮全部走全量校验，并借此把整份缓存按当前盘面刷新重建。
        cache = load_hashcache()
        cache["rounds"] = int(cache.get("rounds", 0)) + 1
        if cache["rounds"] >= HASHCACHE_FULL_EVERY:
            cache["entries"] = {}
            cache["rounds"] = 0

        # 输出目录若正好落在扫描根目录（或其后代）里，必须排除，否则会把自己的结果再扫一遍。
        scan_skip = set(skip_dirs)
        if output_dir is not None:
            scan_skip.add(normcase(output_dir))

        jobs, notices = scan_roots(inputs, scan_skip, output_dir, extra_formats)
        if only_paths:
            # 「重试失败项」通道：按首卷完整路径精确匹配，绝不用子串
            # （避免误伤名字恰好包含同一片段的其他包）。
            # GUI 传来的是原始输入路径（可能含 8.3 短名/相对段），而扫描键
            # 统一经过 resolve()；两侧都 resolve 后再比，避免短路径对不上（v3.7.1 教训）。
            def _retry_key(p) -> str:
                try:
                    return normcase(Path(p).resolve())
                except OSError:
                    return normcase(p)
            wanted = {_retry_key(p) for p in only_paths}
            found = {_retry_key(j.first_volume) for j in jobs}
            jobs = [j for j in jobs if _retry_key(j.first_volume) in wanted]
            for p in only_paths:
                if _retry_key(p) not in found:
                    log.line(f"重试目标未在本轮扫描中出现（可能已处理或被移走）：{p}", "warn")
        if only:
            jobs = [j for j in jobs if only.lower() in j.base.lower()]
        for n in notices:
            log.line(n, "warn")
        if not jobs:
            log.line("没有发现需要处理的压缩包。", "warn")
            log.done("本轮结束：0 个任务。", {"ok": 0, "skip": 0, "partial": 0,
                                        "stopped": False, "outcome": "finished"})
            return {"ok": 0, "skip": 0, "partial": 0, "stopped": False, "outcome": "finished"}

        n_split = sum(1 for j in jobs if j.kind != "single")
        log.line(f"共发现 {len(jobs)} 个任务（单包 {len(jobs) - n_split}，分卷集 {n_split}）。")
        if limit:
            jobs = jobs[:limit]
            log.line(f"按要求只处理前 {limit} 个任务。", "warn")
        log.jobs_found(len(jobs))

        ok = skip = partial = 0
        stopped = False
        for idx, job in enumerate(jobs, 1):
            if stop_check():
                log.line("收到停止指令，本轮到此为止（当前没有正在解压的任务）。", "warn")
                stopped = True
                break
            # P2-1：身份用 job_id，显示文本另带 [序号/总数]（GUI 不受影响）。
            log.item_start(job.job_id, f"[{idx}/{len(jobs)}] {job.base}")
            try:
                status = process_job(job, password, delete, stop_check, log,
                                     sevenzip, state, progress=log.progress,
                                     clean_boxes=clean_boxes, hashcache=cache,
                                     conflict_rename=conflict_rename)
            except Exception as exc:
                log.line("程序异常：" + traceback.format_exc(limit=3), "err")
                status = "skip"
                log.item_end(job.base, "skip", f"程序异常：{exc}",
                             meta={"retriable": True,
                                   "archive": str(job.first_volume), "target": ""})
            if status == "ok":
                ok += 1
            elif status == "partial":
                partial += 1
            else:
                skip += 1

        outcome = "stopped" if stopped else "finished"
        summary = (f"本轮完成：成功 {ok}，未处理 {skip}，部分完成 {partial}"
                   f"{'（中途停止）' if stopped else ''}，"
                   f"用时 {time.time() - t0:.0f} 秒。日志：{log.path}")
        result = {"ok": ok, "skip": skip, "partial": partial,
                  "stopped": stopped, "outcome": outcome}
        log.done(summary, result)
        return result
    finally:
        if cache is not None:
            save_hashcache(cache)  # 失败静默：缓存丢了只是下轮变慢
        release_run_lock(lock)


# ---------------------------------------------------------------- 命令行入口

def _exit_code(result: dict) -> int:
    """P2-6：把本轮结果映射成进程退出码，供脚本/自动化判断成败。

    0 = 全部正常；2 = 启动失败（7z 缺失、锁冲突、输出目录无效等）；
    3 = 用户中途停止；4 = 有任务部分完成/需人工处理。argparse 参数错误
    仍由 argparse 自己以 2 退出（保持原有行为）。
    """
    outcome = (result or {}).get("outcome")
    if outcome == "failed":
        return 2
    if outcome == "stopped" or (result or {}).get("stopped"):
        return 3
    if (result or {}).get("partial"):
        return 4
    return 0


PASSWORD_ENV = "UNPACK_PASSWORD"  # 命令行模式的密码环境变量（不进进程列表）


def _read_password_file(path: str) -> str:
    """--password-file：取文件首行作密码，只去掉行尾换行——首尾空格可能本就是密码的一部分。
    读不出来、不是 UTF-8 或首行为空时抛 ValueError，由 main() 转成参数错误退出。"""
    try:
        # utf-8-sig：记事本另存的 UTF-8 带 BOM，不剥掉就成了密码的第一个字符。
        with open(path, encoding="utf-8-sig") as fh:
            line = fh.readline()
    except FileNotFoundError:
        raise ValueError(f"密码文件不存在：{path}") from None
    except UnicodeDecodeError:
        # 不猜编码：猜错了就是一个「看着对、其实错」的密码，排查起来更难。
        raise ValueError(f"密码文件不是 UTF-8 编码：{path}（请另存为 UTF-8 后重试）") from None
    except OSError as exc:
        raise ValueError(f"无法读取密码文件：{path}（{exc}）") from None
    password = line.rstrip("\r\n")
    if not password:
        raise ValueError(f"密码文件为空（首行没有内容）：{path}")
    return password


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="批量解压助手（命令行模式）")
    ap.add_argument("--password", default="",
                    help="统一解压密码（无密码压缩包可留空）。警告：命令行里的密码会泄露到"
                         "进程列表（其他程序可读取）与 shell 历史，建议改用 --password-file")
    ap.add_argument("--password-file", default=None, metavar="路径",
                    help="从文件首行读取解压密码（UTF-8）。密码来源优先级：--password-file > "
                         f"环境变量 {PASSWORD_ENV} > --password")
    ap.add_argument("--root", "--roots", dest="roots", action="append", default=[],
                    metavar="文件夹",
                    help="压缩包所在文件夹，可重复指定多个；也接受用分号分隔的一条")
    ap.add_argument("--small", default="",
                    help="（兼容旧用法）等同于 --root")
    ap.add_argument("--split", default="",
                    help="（兼容旧用法）等同于 --root")
    ap.add_argument("--out", default="",
                    help="解压结果统一放到的文件夹（留空=按原规则，单包留原处、分卷提到上一层）")
    ap.add_argument("--delete", action="store_true",
                    help="成功后删除原包（默认演练模式，只解压不删除）")
    ap.add_argument("--clean-empty-boxes", action="store_true",
                    help="删除原包后，若压缩包所在的子文件夹已空则一并删除（扫描根目录本身不动）")
    ap.add_argument("--dry-run", action="store_true", help="只扫描并列出任务，不做任何操作")
    ap.add_argument("--only", default="", help="只处理基础名包含该关键词的任务")
    ap.add_argument("--limit", type=int, default=0, help="最多处理 N 个任务")
    ap.add_argument("--extra-formats", action="store_true",
                    help="同时处理 zip/7z/001/z01 分卷（默认只处理 RAR）")
    ap.add_argument("--conflict-rename", action="store_true",
                    help="目标同名时自动改名为 名__2/名__3…（默认跳过等人工处理）")
    ap.add_argument("--sevenzip", default="", metavar="路径",
                    help="自定义 7z.exe 完整路径（默认自动探测安装位置）")
    args = ap.parse_args(argv)

    if args.limit < 0:
        ap.error("--limit 不能为负数")
    # 安全的来源排在前面：老脚本只要补上密码文件或环境变量就能盖过 --password，
    # 不必先改掉原有命令行。环境变量设成空串按没设处理。
    if args.password_file is not None:
        try:
            password = _read_password_file(args.password_file)
        except ValueError as exc:
            ap.error(str(exc))
    else:
        password = os.environ.get(PASSWORD_ENV) or args.password
    if '"' in password:
        # 与 GUI（解压助手.pyw）同一文案：7z 命令行无法接受含双引号的密码。
        # 校验最终生效的密码，三种来源一视同仁。
        ap.error("密码里含有英文双引号，7-Zip 命令行无法正确传递。"
                 "请改用不含双引号的密码后重试。")

    raw_roots: list[str] = []
    for chunk in [*args.roots, args.small, args.split]:
        raw_roots.extend(split_paths(chunk))
    roots, seen = [], set()
    for p in raw_roots:
        key = normcase(Path(p))
        if key not in seen:
            seen.add(key)
            roots.append(Path(p))
    if not roots:
        ap.error("至少提供一个 --root（或用旧参数 --small / --split）")

    class CliReporter(Reporter):
        def item_start(self, name: str, display: str | None = None) -> None:
            print(f"\n==== {display if display is not None else name}")

        def item_end(self, name: str, status: str, detail: str,
                     meta: dict | None = None) -> None:
            print(f"  -> [{status}] {detail}")

        def jobs_found(self, total: int) -> None:
            print(f"  （共 {total} 个任务）")

        def progress(self, name: str, percent: int) -> None:
            print(f"\r    {percent:3d}%", end="", flush=True)

    result = run_scan(roots, password, args.delete, lambda: False,
                      CliReporter(), dry_run=args.dry_run,
                      only=args.only or None, limit=args.limit,
                      output_dir=Path(args.out) if args.out else None,
                      clean_boxes=args.clean_empty_boxes,
                      extra_formats=args.extra_formats,
                      conflict_rename=args.conflict_rename,
                      sevenzip_path=args.sevenzip)
    return _exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
