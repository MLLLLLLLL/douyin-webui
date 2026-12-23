
from __future__ import annotations

import argparse

import json

import logging

import os

import shutil

import sys

import time

from dataclasses import dataclass

from datetime import datetime

from pathlib import Path

from typing import Callable

from urllib.parse import urlsplit

_logger = logging.getLogger(__name__)

CURRENT_FILE = Path(__file__).resolve()

PROJECT_ROOT = CURRENT_FILE.parent.parent

if str(PROJECT_ROOT) not in sys.path:

    sys.path.insert(0, str(PROJECT_ROOT))

from bootstrap import ensure_src_path

ensure_src_path(PROJECT_ROOT)

from playwright.sync_api import sync_playwright

from douyin_get.core.config import get_env_path

from douyin_get.core.paths import get_data_root

from utils.app_paths import get_runtime_root

ROOT_DIR = get_runtime_root()

ENV_PATH = get_env_path(ROOT_DIR)

OUTPUT_DIR = get_data_root() / "cookie"

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

WWW_URL = "https://www.douyin.com/"

LIVE_URL = "https://live.douyin.com/"

AUTO_CLOSE_STREAK = 2

POLL_INTERVAL_SECONDS = 2

CHROME_CANDIDATES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")

# Windows Chrome 默认安装路径
_WINDOWS_CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    os.path.expandvars(r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe"),
    os.path.expandvars(r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe"),
]

StatusCallback = Callable[[str], None]

ConfirmCallback = Callable[["CookieCheckResult", "CookieCheckResult"], bool]


class CookieBrowserUnavailableError(RuntimeError):
    """当前部署无法提供交互式浏览器登录。"""


def browser_login_unavailable_reason() -> str:
    origin = os.getenv("DOUYIN_GET_PUBLIC_ORIGIN", "").strip()
    try:
        parsed = urlsplit(origin)
        local_origin = (
            parsed.scheme in {"http", "https"}
            and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
            and parsed.username is None
            and parsed.password is None
        )
    except ValueError:
        local_origin = False
    if origin and not local_origin:
        return "线上服务无法打开你电脑上的浏览器，请在下方导入 Cookie。"
    if sys.platform.startswith("linux") and not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        return "当前服务没有图形桌面，请在下方导入 Cookie。"
    return ""

def restrict_private_path(path: Path, *, directory: bool = False) -> None:

    if os.name == "nt":

        try:

            import subprocess

            path_str = str(path.resolve())

            # icacls: 移除继承的权限，仅保留当前用户和 SYSTEM

            subprocess.run(

                ["icacls", path_str, "/inheritance:r", "/grant", f"{os.environ['USERNAME']}:{'F' if directory else 'F'}"], 

                check=False, capture_output=True, timeout=10,

            )

        except Exception as exc:

            # 权限加固失败时静默降级，仅记录日志，不阻断流程

            _logger.debug("权限加固失败（静默降级）: %s — %s", path, exc)

        return

    try:

        path.chmod(0o700 if directory else 0o600)

    except OSError as exc:

        _logger.debug("权限加固失败（静默降级）: %s — %s", path, exc)


def harden_private_storage(root_dir: Path | None = None) -> int:
    """启动时统一加固敏感目录权限（幂等，可重复调用）。

    对 datas/secrets 与 datas/cookie 目录递归执行权限加固：
    - POSIX：目录 chmod 0o700、文件 chmod 0o600；
    - Windows：尝试 icacls 移除继承并仅保留当前用户，失败静默降级并打日志。

    返回实际处理的路径数量（目录 + 文件，不含不存在的目录），
    供调用方打印启动日志；调用方无需处理返回值时可直接忽略。

    建议在服务启动路径（如 web_server 启动前）调用一次，
    防止 cookie / .env 等明文密钥文件以宽松权限落盘。
    """
    root = Path(root_dir) if root_dir is not None else ROOT_DIR
    targets: list[Path] = []
    try:
        from douyin_get.core.config import get_env_path
        targets.append(get_env_path(root).parent)  # datas/secrets
    except Exception as exc:
        _logger.debug("定位 datas/secrets 失败（跳过）: %s", exc)
    targets.append(get_data_root() / "cookie")

    processed = 0
    for directory in targets:
        if not directory.is_dir():
            continue
        restrict_private_path(directory, directory=True)
        processed += 1
        for file_path in directory.rglob("*"):
            if file_path.is_file():
                restrict_private_path(file_path)
                processed += 1
    _logger.info("敏感目录权限加固完成: %s", ", ".join(str(t) for t in targets))
    return processed

@dataclass

class CookieCheckResult:

    env_name: str

    cookie_header: str

    cookie_items: list[dict]

    present_names: set[str]

    has_session: bool

    has_webid: bool

    has_ttwid: bool

    has_ms_token: bool

    has_sid: bool

    has_csrf: bool

    is_complete: bool

def build_cookie_header(cookies: list[dict]) -> str:

    return "; ".join(f"{item['name']}={item['value']}" for item in cookies)

def quote_env_value(value: str) -> str:

    escaped = value.replace("\\", "\\\\").replace("'", "\\'")

    return f"'{escaped}'"

def upsert_env_value(env_path: Path, key: str, value: str) -> None:

    if env_path.exists():

        lines = env_path.read_text(encoding="utf-8").splitlines()

    else:

        lines = []

    new_line = f"{key}={quote_env_value(value)}"

    replaced = False

    updated_lines: list[str] = []

    for line in lines:

        if line.startswith(f"{key}="):

            updated_lines.append(new_line)

            replaced = True

        else:

            updated_lines.append(line)

    if not replaced:

        updated_lines.append(new_line)

    env_path.write_text("\n".join(updated_lines) + "\n", encoding="utf-8")

    restrict_private_path(env_path)

def persist_cookie_env(dy_cookies: str, dy_live_cookies: str, env_path: Path | None = None) -> Path:
    """把 Cookie 写入 .env（逐键 upsert）并同步到当前进程环境变量，返回写入路径。

    load_runtime_config() 使用 load_dotenv(override=False)：进程内已加载的旧
    DY_COOKIES / DY_LIVE_COOKIES 不会被 .env 新值覆盖，因此 Web 端刷新 Cookie 后
    必须同时更新 os.environ，否则采集/直播模块在重启前一直用旧 Cookie。
    不改用 override=True：那会让 .env 覆盖部署时显式注入的环境变量。
    """
    target = env_path if env_path is not None else ENV_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    restrict_private_path(target.parent, directory=True)
    upsert_env_value(target, "DY_COOKIES", dy_cookies)
    upsert_env_value(target, "DY_LIVE_COOKIES", dy_live_cookies)
    os.environ["DY_COOKIES"] = dy_cookies
    os.environ["DY_LIVE_COOKIES"] = dy_live_cookies
    return target

def validate_cookie(name: str, cookie_value: str) -> None:

    if not cookie_value.strip():

        raise RuntimeError(

            f"{name} is empty. Please make sure you logged in successfully before the browser closes."

        )

def evaluate_cookie_result(env_name: str, cookies: list[dict]) -> CookieCheckResult:

    present_names = {item["name"] for item in cookies}

    cookie_header = build_cookie_header(cookies)

    has_session = bool(present_names & {"sessionid", "sessionid_ss"})

    has_webid = "s_v_web_id" in present_names

    has_ttwid = "ttwid" in present_names

    has_ms_token = "msToken" in present_names

    has_sid = bool(present_names & {"sid_tt", "uid_tt", "uid_tt_ss"})

    has_csrf = bool(present_names & {"passport_csrf_token", "passport_csrf_token_default"})

    is_complete = (

        has_session

        and has_webid

        and has_ttwid

        and (has_ms_token or has_csrf)

        and (has_sid or has_csrf)

        and len(present_names) >= 6

        and len(cookie_header) >= 120

    )

    return CookieCheckResult(

        env_name=env_name,

        cookie_header=cookie_header,

        cookie_items=cookies,

        present_names=present_names,

        has_session=has_session,

        has_webid=has_webid,

        has_ttwid=has_ttwid,

        has_ms_token=has_ms_token,

        has_sid=has_sid,

        has_csrf=has_csrf,

        is_complete=is_complete,

    )

def format_cookie_status(result: CookieCheckResult) -> str:

    return (

        f"{result.env_name}: "

        f"count={len(result.present_names)}, "

        f"session={result.has_session}, "

        f"s_v_web_id={result.has_webid}, "

        f"ttwid={result.has_ttwid}, "

        f"msToken={result.has_ms_token}, "

        f"sid/uid={result.has_sid}, "

        f"csrf={result.has_csrf}, "

        f"complete={result.is_complete}"

    )

def emit_status(message: str, status_callback: StatusCallback | None = None) -> None:

    if status_callback is not None:

        status_callback(message)

    else:

        print(message)

def wait_for_complete_cookies(

    context,

    status_callback: StatusCallback | None = None,

) -> tuple[CookieCheckResult, CookieCheckResult]:

    streak = 0

    last_status = None

    while True:

        try:

            www_result = evaluate_cookie_result("DY_COOKIES", context.cookies([WWW_URL]))

            live_result = evaluate_cookie_result("DY_LIVE_COOKIES", context.cookies([LIVE_URL]))

        except Exception as exc:

            raise RuntimeError(

                "Browser was closed before complete cookies were detected."

            ) from exc

        current_status = (

            tuple(sorted(www_result.present_names)),

            tuple(sorted(live_result.present_names)),

            www_result.is_complete,

            live_result.is_complete,

        )

        if current_status != last_status:

            emit_status("", status_callback)

            emit_status(format_cookie_status(www_result), status_callback)

            emit_status(format_cookie_status(live_result), status_callback)

            last_status = current_status

        if www_result.is_complete and live_result.is_complete:

            streak += 1

            emit_status(f"Complete cookies detected ({streak}/{AUTO_CLOSE_STREAK}).", status_callback)

            if streak >= AUTO_CLOSE_STREAK:

                return www_result, live_result

        else:

            streak = 0

        time.sleep(POLL_INTERVAL_SECONDS)

def resolve_chrome_executable() -> str | None:
    browsers_root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if browsers_root:
        root = Path(browsers_root)
        chrome_dirs = sorted(root.glob("chromium-*"))
        if chrome_dirs:
            bundled = chrome_dirs[-1] / "chrome-win64" / "chrome.exe"
            if bundled.is_file():
                return str(bundled)

    # 1. 通过 PATH 查找（Linux/Unix 和 PATH 中有 Chrome 的 Windows 环境）
    for candidate in CHROME_CANDIDATES:
        path = shutil.which(candidate)
        if path:
            return path

    # 2. Windows 默认安装路径
    if os.name == "nt":
        for win_path in _WINDOWS_CHROME_PATHS:
            expanded = os.path.expandvars(win_path)
            if os.path.isfile(expanded):
                return expanded

    # 3. Playwright 自带的 Chromium（我们之前安装的）
    try:
        import subprocess
        result = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "--dry-run"],
            capture_output=True, text=True, timeout=10
        )
        for line in result.stdout.splitlines():
            if "chromium" in line and "chromium-headless" not in line:
                # playwright 的 chromium 路径通常位于 %USERPROFILE%/AppData/Local/ms-playwright
                pw_base = Path(os.path.expandvars(r"%LOCALAPPDATA%\ms-playwright"))
                # 找最新的 chromium-xxx 目录
                chrome_dirs = sorted(pw_base.glob("chromium-*"))
                if chrome_dirs:
                    chrome_exe = chrome_dirs[-1] / "chrome-win64" / "chrome.exe"
                    if chrome_exe.exists():
                        return str(chrome_exe)
    except Exception:
        pass

    return None
def confirm_cookie_capture(

    www_result: CookieCheckResult,

    live_result: CookieCheckResult,

    confirm_callback: ConfirmCallback | None = None,

    status_callback: StatusCallback | None = None,

    auto_confirm: bool = False,

) -> bool:

    emit_status("", status_callback)

    emit_status("Cookie capture check:", status_callback)

    emit_status(format_cookie_status(www_result), status_callback)

    emit_status(format_cookie_status(live_result), status_callback)

    if confirm_callback is not None:

        return confirm_callback(www_result, live_result)

    if auto_confirm or not sys.stdin.isatty():

        emit_status("Non-interactive mode detected. Saving captured cookies automatically.", status_callback)

        return True

    answer = input("Confirm these cookies should be saved and used? [Y/n]: ").strip().lower()

    return answer in {"", "y", "yes"}

def capture_cookies(

    write_env: bool,

    status_callback: StatusCallback | None = None,

    confirm_callback: ConfirmCallback | None = None,

    auto_confirm: bool = False,

) -> tuple[str, str, Path]:

    unavailable_reason = browser_login_unavailable_reason()
    if unavailable_reason:
        raise CookieBrowserUnavailableError(unavailable_reason)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    output_path = OUTPUT_DIR / f"douyin_cookies_{timestamp}.json"

    chrome_executable = resolve_chrome_executable()

    if chrome_executable is None:

        raise CookieBrowserUnavailableError(

            "未找到可用浏览器。请重装桌面版，或安装 Google Chrome。"

        )

    with sync_playwright() as playwright:

        browser = playwright.chromium.launch(

            headless=False,

            executable_path=chrome_executable,

            args=["--disable-blink-features=AutomationControlled"],

        )

        context = browser.new_context(locale="zh-CN")

        www_page = context.new_page()

        live_page = context.new_page()

        emit_status("Browser started.", status_callback)

        emit_status(f"Tab 1: {WWW_URL}", status_callback)

        emit_status(f"Tab 2: {LIVE_URL}", status_callback)

        emit_status("", status_callback)

        emit_status("1. Log in to Douyin in both tabs.", status_callback)

        emit_status("2. If a captcha appears, complete it manually.", status_callback)

        emit_status("3. The script will keep checking cookies automatically.", status_callback)

        emit_status("4. Once complete cookies are detected, the browser will close automatically.", status_callback)

        www_page.goto(WWW_URL, wait_until="domcontentloaded")

        live_page.goto(LIVE_URL, wait_until="domcontentloaded")

        www_result, live_result = wait_for_complete_cookies(context, status_callback=status_callback)

        emit_status("", status_callback)

        emit_status("Complete cookies confirmed. Closing browser automatically...", status_callback)

        browser.close()

    if not confirm_cookie_capture(

        www_result,

        live_result,

        confirm_callback=confirm_callback,

        status_callback=status_callback,

        auto_confirm=auto_confirm,

    ):

        raise RuntimeError("User did not confirm cookie capture.")

    www_cookies = www_result.cookie_items

    live_cookies = live_result.cookie_items

    dy_cookies = www_result.cookie_header

    dy_live_cookies = live_result.cookie_header

    validate_cookie("DY_COOKIES", dy_cookies)

    validate_cookie("DY_LIVE_COOKIES", dy_live_cookies)

    payload = {

        "captured_at": datetime.now().isoformat(timespec="seconds"),

        "dy_cookies": dy_cookies,

        "dy_live_cookies": dy_live_cookies,

        "www_cookie_items": www_cookies,

        "live_cookie_items": live_cookies,

    }

    # 写 cookie 前统一加固敏感目录权限（datas/secrets、datas/cookie，幂等）
    harden_private_storage()

    # 再写临时文件 + 原子替换，避免明文 cookie 短暂以默认权限落盘
    tmp_path = output_path.with_suffix(".json.tmp")
    tmp_path.write_text(

        json.dumps(payload, ensure_ascii=False, indent=2),

        encoding="utf-8",

    )

    restrict_private_path(tmp_path)

    os.replace(tmp_path, output_path)

    restrict_private_path(output_path)

    if write_env:

        # 写 .env 成功后同步 os.environ，Web 端刷新 Cookie 无需重启即生效（见 persist_cookie_env）
        persist_cookie_env(dy_cookies, dy_live_cookies)

    return dy_cookies, dy_live_cookies, output_path

def get_cookie_status() -> dict:
    """读取已保存的 cookie 状态，返回可供 dashboard 使用的字典。"""
    try:
        from douyin_get.core.config import load_runtime_config
        cfg = load_runtime_config()
        if cfg.dy_cookies.strip() or cfg.dy_live_cookies.strip():
            # 尝试解析 cookie 项目以获取详细信息
            items = _parse_cookie_string_to_items(cfg.dy_cookies or cfg.dy_live_cookies)
            expiry_str = _find_earliest_expiry(items)
            return {
                "available": True,
                "message": f"已配置，{len(items)} 条 cookie，有效期至 {expiry_str}" if expiry_str else "已配置",
                "cookie_count": len(items),
                "expiry": expiry_str or "未知",
            }
        return {"available": False, "message": "Cookie 未配置"}
    except Exception as e:
        # 不把内部异常细节返回给 API（防信息泄露），仅记录日志
        _logger.warning("读取 cookie 状态失败: %s", e)
        return {"available": False, "message": "读取 Cookie 状态失败，请检查配置文件"}


def get_cookie_info() -> dict:
    """读取已保存的 cookie，返回脱敏后的信息供前端展示（不含 cookie 值）。"""
    try:
        from douyin_get.core.config import load_runtime_config
        cfg = load_runtime_config()
        if not cfg.dy_cookies.strip() and not cfg.dy_live_cookies.strip():
            return {"cookies": [], "message": "Cookie 未配置，请导入 Cookie 或在本机登录"}

        items = _parse_cookie_string_to_items(cfg.dy_cookies or cfg.dy_live_cookies)
        expiry_str = _find_earliest_expiry(items)
        # 移除敏感 value 字段，仅保留元数据
        safe_items = [
            {
                "name": item["name"],
                "domain": item.get("domain", ".douyin.com"),
                "expires": item.get("expires", "会话"),
            }
            for item in items
        ]
        return {
            "cookies": safe_items,
            "message": f"{len(safe_items)} 条 cookie",
            "expiry": expiry_str or "未知",
            "dy_cookie_count": len(_parse_cookie_string_to_items(cfg.dy_cookies)),
            "dy_live_cookie_count": len(_parse_cookie_string_to_items(cfg.dy_live_cookies)),
        }
    except Exception:
        return {"cookies": [], "message": "读取 Cookie 信息失败"}


def _parse_cookie_string_to_items(cookie_str: str) -> list[dict]:
    """将 cookie 字符串（name=value; name=value）解析为前兼容的列表。"""
    items: list[dict] = []
    for pair in cookie_str.split(";"):
        pair = pair.strip()
        if "=" not in pair:
            continue
        name, value = pair.split("=", 1)
        items.append({
            "name": name.strip(),
            "value": value.strip(),
            "domain": ".douyin.com",
            "expires": "会话",
        })
    return items


def _find_earliest_expiry(cookies: list[dict]) -> str | None:
    """尝试从 cookie JSON 文件中找到最早过期时间（如存在持久化文件）。"""
    try:
        output_dir = OUTPUT_DIR  # 已在模块顶部定义
        if not output_dir.is_dir():
            return None
        json_files = sorted(output_dir.glob("douyin_cookies_*.json"), reverse=True)
        if not json_files:
            return None
        data = json.loads(json_files[0].read_text(encoding="utf-8"))
        www_items = data.get("www_cookie_items", [])
        live_items = data.get("live_cookie_items", [])
        # 手工导入后不能沿用旧浏览器快照的有效期。
        current = {item["name"]: item["value"] for item in cookies}
        all_items = []
        for items in (www_items, live_items):
            if {item["name"]: item["value"] for item in items} == current:
                all_items.extend(items)
        timestamps = []
        for c in all_items:
            exp = c.get("expires")
            if exp and isinstance(exp, (int, float)) and exp > 0:
                timestamps.append(exp)
        if timestamps:
            earliest = datetime.fromtimestamp(min(timestamps))
            return earliest.strftime("%Y-%m-%d %H:%M")
    except Exception:
        pass
    return None


def parse_args() -> argparse.Namespace:

    parser = argparse.ArgumentParser(

        description="Open Douyin pages in a browser and capture DY_COOKIES / DY_LIVE_COOKIES."

    )

    parser.add_argument(

        "--write-env",

        action="store_true",

        help="Write captured cookies back to the runtime secrets .env file.",

    )

    parser.add_argument(

        "--yes",

        action="store_true",

        help="Skip the interactive confirmation step and save cookies automatically.",

    )

    return parser.parse_args()

def main() -> int:

    args = parse_args()

    try:

        dy_cookies, dy_live_cookies, output_path = capture_cookies(

            write_env=args.write_env,

            auto_confirm=args.yes,

        )

    except KeyboardInterrupt:

        print("\nCancelled by user.")

        return 1

    except Exception as exc:

        print(f"\nFailed to capture cookies: {exc}")

        return 1

    print("")

    print("Capture complete.")

    print(f"DY_COOKIES length: {len(dy_cookies)}")

    print(f"DY_LIVE_COOKIES length: {len(dy_live_cookies)}")

    print(f"Saved JSON: {output_path}")

    if args.write_env:

        print(f"Updated .env: {ENV_PATH}")

    else:

        print("Run again with --write-env if you want to update .env automatically.")

    return 0

if __name__ == "__main__":

    sys.exit(main())
