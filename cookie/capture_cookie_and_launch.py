
from __future__ import annotations

import argparse

import subprocess

import sys

try:

    from .get_douyin_cookie import ROOT_DIR, capture_cookies

except ImportError:

    from get_douyin_cookie import ROOT_DIR, capture_cookies

LAUNCH_TARGETS = {

    "main": ["app_entry.py", "--mode", "data"],

    "live": ["app_entry.py", "--mode", "live"],

}

FROZEN_MODES = {

    "main": "data",

    "live": "live",

}

def parse_args() -> argparse.Namespace:

    parser = argparse.ArgumentParser(

        description="Capture Douyin cookies, update .env, then launch a project entrypoint."

    )

    parser.add_argument(

        "--target",

        choices=sorted(LAUNCH_TARGETS),

        default="main",

        help="Which project entrypoint to launch after cookies are captured.",

    )

    return parser.parse_args()

def launch_target(target: str) -> int:

    if getattr(sys, "frozen", False):

        exe_path = ROOT_DIR / "douyin_get.exe"

        print("")

        print(f"Launching target: {target}")

        print(f"Executable: {exe_path}")

        print("")

        return subprocess.run(

            [str(exe_path), "--mode", FROZEN_MODES[target]],

            cwd=ROOT_DIR,

            check=False,

        ).returncode

    argv = LAUNCH_TARGETS[target]

    print("")

    print(f"Launching target: {target}")

    print(f"Command: {sys.executable} {' '.join(argv)}")

    print("")

    return subprocess.run(

        [sys.executable, *argv],

        cwd=ROOT_DIR,

        check=False,

    ).returncode

def main() -> int:

    args = parse_args()

    try:

        _, _, output_path = capture_cookies(write_env=True)

    except KeyboardInterrupt:

        print("\nCancelled by user.")

        return 1

    except Exception as exc:

        print(f"\nFailed to capture cookies: {exc}")

        return 1

    print("")

    print("Cookies captured and .env updated.")

    print(f"Cookie snapshot: {output_path}")

    return launch_target(args.target)

if __name__ == "__main__":

    sys.exit(main())
