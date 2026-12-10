# -*- coding: utf-8 -*-
"""给发布物算 SHA-256 校验值（只读，不修改被校验的文件）。

用法：
    python 生成校验值.py 路径\批量解压助手.exe

会在同目录写出「批量解压助手.exe.sha256」，内容形如：
    <64 位哈希> *批量解压助手.exe

本工具只读源文件、只新增一个 .sha256 文本，绝不覆盖或删除任何发布数据。
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("用法：python 生成校验值.py <文件>", file=sys.stderr)
        return 2
    target = Path(argv[1])
    if not target.is_file():
        print(f"文件不存在或不是文件：{target}", file=sys.stderr)
        return 1
    digest = sha256_of(target)
    out = target.with_name(target.name + ".sha256")
    out.write_text(f"{digest} *{target.name}\n", encoding="utf-8")
    print(f"{digest} *{target.name}")
    print(f"校验值已写入：{out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))