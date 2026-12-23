# coding=utf-8
"""
清理被 AI 工具注入的"新手备注"中文注释(仅删除整行注释,不做字符串内替换)。

用法:
    python scripts/cleanup_js_comments.py            # dry-run,只报告
    python scripts/cleanup_js_comments.py --apply    # 实际清理(自动备份到 backups/)

原理:
- 仅匹配行首独立注释行:``// 新手备注 ...`` 与 ``/* 新手备注 ... */``
- 不会触碰字符串、模板字面量或其他注释
- 清理前将原文件复制到 backups/ 以便回滚
"""

import argparse
import io
import re
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

TARGETS = [
    PROJECT_ROOT / "third_party" / "js" / "dy_live_sign.js",
    PROJECT_ROOT / "services" / "collect" / "douyin.js",
]

LINE_COMMENT_RE = re.compile(r"^\s*//\s*新手备注.*$")
BLOCK_COMMENT_RE = re.compile(r"^\s*/\*\s*新手备注.*\*/\s*$")


def count_garbage(path: Path) -> int:
    with io.open(path, "r", encoding="utf-8") as fh:
        lines = fh.readlines()
    return sum(1 for ln in lines if LINE_COMMENT_RE.match(ln) or BLOCK_COMMENT_RE.match(ln))


def cleanup(path: Path, backup_dir: Path) -> int:
    with io.open(path, "r", encoding="utf-8") as fh:
        lines = fh.readlines()
    kept = [ln for ln in lines if not (LINE_COMMENT_RE.match(ln) or BLOCK_COMMENT_RE.match(ln))]
    removed = len(lines) - len(kept)
    if removed == 0:
        return 0
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"{path.name}.newbie-comments.bak"
    shutil.copy2(path, backup)
    with io.open(path, "w", encoding="utf-8", newline="") as fh:
        fh.writelines(kept)
    return removed


def main() -> int:
    parser = argparse.ArgumentParser(description="清理 JS 中注入的'新手备注'注释")
    parser.add_argument("--apply", action="store_true", help="实际清理并备份;缺省为 dry-run")
    args = parser.parse_args()

    backup_dir = PROJECT_ROOT / "backups" / "newbie-comments"
    total = 0
    for path in TARGETS:
        if not path.exists():
            print(f"[skip] 不存在: {path}")
            continue
        n = count_garbage(path)
        if args.apply:
            removed = cleanup(path, backup_dir)
            print(f"[done] {path.relative_to(PROJECT_ROOT)}: 删除 {removed} 行注释, 备份到 {backup_dir}")
            total += removed
        else:
            print(f"[dry]  {path.relative_to(PROJECT_ROOT)}: 将删除 {n} 行注释")
    if not args.apply:
        print("\n[提示] dry-run 模式未修改文件。加 --apply 执行清理。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
