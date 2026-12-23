"""Read-only HTTP checks for the cloud-live server deployment (stdlib only)."""

import argparse
import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward the access key to a redirect target.


def check_server(url, access_key):
    target = urlsplit(url)
    if (target.scheme not in {"http", "https"} or not target.hostname
            or target.username or target.password or target.query or target.fragment
            or target.path not in {"", "/"}):
        raise ValueError("URL 必须是无账号、查询参数和路径前缀的 http(s) 服务地址")
    if target.scheme == "http" and target.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("远程检查请使用 HTTPS；HTTP 仅允许本机回环地址")
    if len(access_key.strip()) < 16:
        raise ValueError("请通过 DOUYIN_GET_ACCESS_KEY 提供至少 16 字符的访问密钥")

    opener = build_opener(NoRedirect())
    base = url.rstrip("/")

    def request(path, *, token=None, data=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            with opener.open(Request(base + path, data=data, headers=headers), timeout=15) as response:
                return response.status, response.read()
        except HTTPError as exc:
            return exc.code, exc.read()

    def expect(path, status, **kwargs):
        actual, body = request(path, **kwargs)
        if actual != status:
            raise ValueError(f"{path} 期望 HTTP {status}，实际 HTTP {actual}")
        return body

    home = expect("/", 200)
    if (b"/static/react/assets/login-" not in home
            or b"/static/react/assets/main-" in home or b"/static/app.js" in home):
        raise ValueError("未登录访问首页时应只返回 React 登录页")
    home = expect("/", 200, token=access_key)
    if b"/static/react/assets/main-" not in home:
        raise ValueError("首页未返回预期的 React Web 控制台")
    expect("/static/react/index.html", 200, token=access_key)
    expect("/legacy", 308, token=access_key)
    expect("/api/live/monitors", 401)
    expect("/api/live/monitors", 403, token="invalid-release-check-token")
    expect("/openapi.json", 401)
    payload = json.loads(expect("/api/live/monitors", 200, token=access_key))
    if payload.get("success") is not True or not isinstance(payload.get("data"), list):
        raise ValueError("直播列表接口返回业务错误")
    body = json.loads(expect("/api/transcribe/upload-draft", 403, token=access_key, data=b""))
    if body.get("detail", {}).get("code") != "upload_disabled":
        raise ValueError("云端直播部署应在读取媒体上传前返回 upload_disabled")
    print("PASS：登录页、认证后首页、静态资源、缺失/错误密钥、文档认证、直播接口和上传禁用")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    try:
        check_server(args.url, os.environ.get("DOUYIN_GET_ACCESS_KEY", "").strip())
    except (ValueError, URLError, TimeoutError, OSError) as exc:
        print(f"FAIL：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
