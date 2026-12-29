#!/usr/bin/env python3
"""把仓库内的钩子装进 .git/hooks（换机器后跑一次即可，可重复执行）。"""

from __future__ import annotations

import shutil
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "scripts" / "hooks" / "pre-commit"
DST = ROOT / ".git" / "hooks" / "pre-commit"


def main() -> int:
    if not SRC.exists():
        print(f"找不到钩子模板：{SRC}", file=sys.stderr)
        return 1
    if not (ROOT / ".git").exists():
        print("当前目录不是 git 仓库根目录", file=sys.stderr)
        return 1
    DST.parent.mkdir(parents=True, exist_ok=True)
    if DST.exists() and "check_file_sizes.py" not in DST.read_text(
        encoding="utf-8", errors="ignore"
    ):
        backup = DST.with_suffix(".bak")
        shutil.copy2(DST, backup)
        print(f"已备份原有钩子到 {backup}")
    shutil.copy2(SRC, DST)
    DST.chmod(DST.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    print(f"已安装 pre-commit -> {DST}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
