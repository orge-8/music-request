#!/usr/bin/env python3
"""提交前检查：单个文件超过 20 KB 就拒绝提交。

为什么：agent 每次读文件都要把内容塞进上下文。文件越大，真正用于思考的空间越小，
而且它会反复读——一次超标，之后每次任务都付这笔钱。5,000 token ≈ 20 KB
（字节数 ÷ 4 估算）是本项目定的线。

存量豁免：钩子装上之前就已经超标的文件记在 `scripts/file_size_baseline.json`，
只要不再变大就放行。否则每改一行 `plugin.py` 都会被拦，钩子必然被 `--no-verify`
绕过——那还不如不装。新增文件、或已豁免文件继续变大，一律拒绝。

用法：
    python scripts/check_file_sizes.py                 # 检查暂存区（pre-commit 调用）
    python scripts/check_file_sizes.py --write-baseline # 重新生成基线（需人工 review）
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE_PATH = ROOT / "scripts" / "file_size_baseline.json"

#: 单个文件的体积上限（字节）。≈ 5,000 token。
LIMIT_BYTES = 20_000

#: agent 不会去读的文件：锁文件、构建产物、自动生成物。不查。
SKIP_SUFFIXES = (
    ".lock", ".min.js", ".min.css", ".map", ".snap", ".svg", ".png", ".jpg",
    ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2", ".ttf", ".mp3", ".m4a",
)
SKIP_NAMES = {
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "poetry.lock",
    "Pipfile.lock", "uv.lock", "Cargo.lock",
}
SKIP_PREFIXES = ("dist/", "build/", "node_modules/", ".venv/", "data/")


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout


def _staged_paths() -> list[str]:
    """暂存区里新增/修改的文件（不含删除），用 NUL 分隔以兼容中文路径。"""
    out = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout
    return [p for p in out.split("\0") if p]


def _index_size(path: str) -> int:
    """读暂存区里的大小（而不是工作区），避免「只暂存了一部分」时误判。"""
    try:
        return int(_git("cat-file", "-s", f":{path}").strip())
    except (subprocess.CalledProcessError, ValueError):
        return -1


def _skipped(path: str) -> bool:
    name = Path(path).name
    return (
        name in SKIP_NAMES
        or path.endswith(SKIP_SUFFIXES)
        or path.startswith(SKIP_PREFIXES)
        or path == "scripts/file_size_baseline.json"
    )


def _load_baseline() -> dict[str, int]:
    if not BASELINE_PATH.exists():
        return {}
    try:
        return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def _kb(size: int) -> str:
    return f"{size / 1024:.1f} KB（约 {size / 4096:.1f}k token）"


def check() -> int:
    baseline = _load_baseline()
    offenders: list[tuple[str, int, int]] = []  # (path, size, 基线值或 -1)

    for path in _staged_paths():
        if _skipped(path):
            continue
        size = _index_size(path)
        if size < 0 or size <= LIMIT_BYTES:
            continue
        allowed = baseline.get(path, -1)
        if allowed >= size:
            continue  # 存量文件，没有变大
        offenders.append((path, size, allowed))

    if not offenders:
        return 0

    print("\n提交被拒绝：以下文件超过 20 KB 上限（≈5,000 token）\n", file=sys.stderr)
    for path, size, allowed in offenders:
        if allowed > 0:
            growth = size - allowed
            print(
                f"  ✗ {path}  {_kb(size)}，比豁免基线大了 {growth / 1024:.1f} KB",
                file=sys.stderr,
            )
            print(
                f"    这个文件已超标，别再往里加东西——把新功能拆到新文件，"
                f"或先把已有内容移出去。",
                file=sys.stderr,
            )
        else:
            print(f"  ✗ {path}  {_kb(size)}", file=sys.stderr)
            print(
                "    请按功能拆成几个文件再提交（一个文件只放一类职责）。",
                file=sys.stderr,
            )
    print(
        "\n为什么有这条线：agent 每次读文件都要把内容塞进上下文，文件越大越容易"
        "\n读漏、改错。存量超标文件已记入 scripts/file_size_baseline.json，"
        "\n只要不再变大就不拦。\n",
        file=sys.stderr,
    )
    return 1


def write_baseline() -> int:
    """把当前工作区里所有超标文件记进基线。仅供人工确认后执行。"""
    sizes: dict[str, int] = {}
    for path in _git("ls-files", "-z").split("\0"):
        if not path or _skipped(path):
            continue
        full = ROOT / path
        if not full.is_file():
            continue
        size = full.stat().st_size
        if size > LIMIT_BYTES:
            sizes[path] = size
    BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
    BASELINE_PATH.write_text(
        json.dumps(dict(sorted(sizes.items())), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"已写入基线：{len(sizes)} 个超标文件 -> {BASELINE_PATH.relative_to(ROOT)}")
    for path, size in sorted(sizes.items(), key=lambda kv: -kv[1]):
        print(f"  {path}  {_kb(size)}")
    return 0


if __name__ == "__main__":
    sys.exit(write_baseline() if "--write-baseline" in sys.argv else check())
