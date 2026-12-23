
from __future__ import annotations

import argparse

import os

import shutil

import sys

from pathlib import Path

import runpy

CURRENT_FILE = Path(__file__).resolve()

PROJECT_ROOT = CURRENT_FILE.parent

if str(PROJECT_ROOT) not in sys.path:

    sys.path.insert(0, str(PROJECT_ROOT))

from bootstrap import ensure_src_path

ensure_src_path(PROJECT_ROOT)

from utils.app_paths import get_bundle_root, get_runtime_root

RUNTIME_ROOT = get_runtime_root()

BUNDLE_ROOT = get_bundle_root()

TARGET_MODULES = {

    "data": "main",

    "live": "dy_live.server",


}

def _node_version_key(bin_dir: Path) -> tuple[int, ...]:

    version = bin_dir.parent.name.removeprefix("v")

    parts: list[int] = []

    for item in version.split("."):

        try:

            parts.append(int(item))

        except ValueError:

            parts.append(-1)

    return tuple(parts)

def _iter_nvm_node_bins() -> list[Path]:

    roots: list[Path] = []

    nvm_dir = os.environ.get("NVM_DIR")

    if nvm_dir:

        roots.append(Path(nvm_dir).expanduser())

    home = os.environ.get("HOME")

    if home:

        roots.append(Path(home).expanduser() / ".nvm")

    seen_roots: set[Path] = set()

    bins: list[Path] = []

    for root in roots:

        root = root.resolve()

        if root in seen_roots:

            continue

        seen_roots.add(root)

        current_bin = root / "current" / "bin"

        if (current_bin / "node").is_file():

            bins.append(current_bin)

        versions_root = root / "versions" / "node"

        if not versions_root.is_dir():

            continue

        for bin_dir in sorted(versions_root.glob("*/bin"), key=_node_version_key, reverse=True):

            if (bin_dir / "node").is_file():

                bins.append(bin_dir)

    unique: list[Path] = []

    seen_bins: set[Path] = set()

    for bin_dir in bins:

        resolved = bin_dir.resolve()

        if resolved in seen_bins:

            continue

        seen_bins.add(resolved)

        unique.append(resolved)

    return unique

def ensure_javascript_runtime_path() -> Path | None:

    if shutil.which("node"):

        return None

    current_path = os.environ.get("PATH", "")

    path_entries = [entry for entry in current_path.split(os.pathsep) if entry]

    for bin_dir in _iter_nvm_node_bins():

        bin_text = str(bin_dir)

        if bin_text in path_entries:

            return bin_dir

        os.environ["PATH"] = os.pathsep.join([bin_text, *path_entries])

        return bin_dir

    return None

def parse_args() -> argparse.Namespace:

    parser = argparse.ArgumentParser(description="douyin_get unified entrypoint.")

    parser.add_argument(

        "--mode",

        choices=["data", "live", "batch", "check", "capture-cookies"],

        default="data",

        help="Run data spider, live listener, batch engine, or a self-check.",

    )

    parser.add_argument(

        "--live",

        dest="live_input",

        help="Live room URL or room id when mode=live.",

    )

    parser.add_argument("--data-mode", choices=["single", "user", "search"], help="Data crawl mode when mode=data.")

    parser.add_argument("--work-url", help="Work URL when mode=data and data-mode=single.")

    parser.add_argument("--user-url", help="User URL when mode=data and data-mode=user.")

    parser.add_argument("--query", help="Search keyword when mode=data and data-mode=search.")

    parser.add_argument("--save-media", action="store_true", help="Download media when mode=data.")

    parser.add_argument("--save-excel", action="store_true", help="Export Excel when mode=data.")

    parser.add_argument("--save-unified", action="store_true", help="Write unified SQLite/CSV when mode=data.")

    parser.add_argument("--output-dir", help="Optional output directory for media and Excel when mode=data.")

    parser.add_argument("--collect-session", help="Collect session id when mode=data.")

    parser.add_argument("--resume-collect", action="store_true", help="Resume a collect session when mode=data.")

    parser.add_argument(
        "--skip-collected-works",
        action="store_true",
        help="Skip user-page works already completed in the matching collect session.",
    )

    parser.add_argument("--video-quality", help="Preferred video quality when mode=data.")

    parser.add_argument(
        "--skip-downloaded-media",
        action="store_true",
        help="Skip batch media whose saved local files already exist.",
    )

    parser.add_argument("--task", help="Batch task name when mode=batch.")

    parser.add_argument("--target", action="append", help="Temporary batch target when mode=batch.")

    parser.add_argument("--batch-csv-root", help="Custom CSV root directory when mode=batch.")

    parser.add_argument("--watch", action="store_true", help="Keep batch posts collection running in the background.")

    parser.add_argument("--watch-interval", type=int, default=15, help="Background watch interval in minutes.")

    parser.add_argument("--watch-session", default="auto", help="Background watch session id when mode=batch.")

    parser.add_argument("--watch-once", action="store_true", help="Run one background watch cycle when mode=batch.")

    parser.add_argument(

        "--action",

        choices=["all", "profile", "posts", "comments", "comments_replies"],

        default="all",

        help="Batch action when mode=batch.",

    )

    parser.add_argument("--list-tasks", action="store_true", help="List batch tasks when mode=batch.")

    parser.add_argument("--batch-check", action="store_true", help="Validate batch config when mode=batch.")

    parser.add_argument("--yes", action="store_true", help="Skip interactive confirmation for cookie capture.")

    return parser.parse_args()

def run_module(module_name: str, argv: list[str]) -> int:

    old_argv = sys.argv[:]

    sys.argv = argv

    try:

        runpy.run_module(module_name, run_name="__main__")

    finally:

        sys.argv = old_argv

    return 0

def run_capture_cookies(auto_confirm: bool) -> int:

    from cookie.get_douyin_cookie import capture_cookies  # noqa: PLC0415

    dy_cookies, dy_live_cookies, output_path = capture_cookies(

        write_env=True,

        auto_confirm=auto_confirm,

    )

    print("")

    print("Capture complete.")

    print(f"DY_COOKIES length: {len(dy_cookies)}")

    print(f"DY_LIVE_COOKIES length: {len(dy_live_cookies)}")

    print(f"Saved JSON: {output_path}")

    return 0

def run_check() -> int:

    print(f"runtime_root={RUNTIME_ROOT}")

    print(f"bundle_root={BUNDLE_ROOT}")

    for name, module_name in TARGET_MODULES.items():

        print(f"{name}_module={module_name}")

    import main  # noqa: PLC0415,F401

    import dy_live.server  # noqa: PLC0415,F401


    print("component_imports_ok=True")

    return 0

def main() -> int:

    ensure_javascript_runtime_path()

    args = parse_args()

    if args.mode == "check":

        return run_check()

    if args.mode == "capture-cookies":

        return run_capture_cookies(auto_confirm=args.yes)

    if args.mode == "data":

        if not args.data_mode:

            raise SystemExit("--mode data requires --data-mode {single,user,search}")

        argv = ["main.py"]

        if args.data_mode:

            argv.extend(["--data-mode", args.data_mode])

        if args.work_url:

            argv.extend(["--work-url", args.work_url])

        if args.user_url:

            argv.extend(["--user-url", args.user_url])

        if args.query:

            argv.extend(["--query", args.query])

        if args.save_media:

            argv.append("--save-media")

        if args.save_excel:

            argv.append("--save-excel")

        if args.save_unified:

            argv.append("--save-unified")

        if args.output_dir:

            argv.extend(["--output-dir", args.output_dir])

        if args.collect_session:

            argv.extend(["--collect-session", args.collect_session])

        if args.resume_collect:

            argv.append("--resume-collect")

        if args.skip_collected_works:

            argv.append("--skip-collected-works")

        if args.video_quality:

            argv.extend(["--video-quality", args.video_quality])

        return run_module(TARGET_MODULES["data"], argv)

    if args.mode == "live":

        argv = ["server.py"]

        if args.live_input:

            argv.extend(["--live", args.live_input])

        return run_module(TARGET_MODULES["live"], argv)

    raise ValueError(f"Unsupported mode: {args.mode}")

if __name__ == "__main__":

    raise SystemExit(main())
