"""Real HTTP range responses must not publish an incomplete legacy video."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
import requests

from utils import data_util
from utils.media_catalog import completed_media_records


@pytest.fixture
def transfer(tmp_path, monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_RUNTIME_ROOT", str(tmp_path))
    target = tmp_path / "custom_media"
    target.mkdir()
    partial = target / "clip.mp4.part"
    partial.write_bytes(b"01")
    state = {"status": 206, "headers": {}, "body": b"", "ranges": [], "responses": []}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            state["ranges"].append(self.headers.get("Range"))
            self.send_response(state["status"])
            self.send_header("Connection", "close")
            self.send_header("Content-Type", "video/mp4")
            for key, value in state["headers"].items():
                self.send_header(key, value)
            chunked = "Content-Length" not in state["headers"]
            if chunked:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            body = state["body"]
            try:
                self.wfile.write((f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n")
                                 if chunked and body else (b"0\r\n\r\n" if chunked else body))
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    worker.start()
    session = requests.Session()
    session.trust_env = False

    def get(*args, **kwargs):
        response = session.get(*args, **kwargs)
        state["responses"].append(response)
        return response

    monkeypatch.setattr(data_util.requests, "get", get)
    monkeypatch.setattr(data_util, "validate_download_url", lambda url: url)

    def run(headers, body, *, status=206):
        state.update(headers=headers, body=body, status=status)
        data_util.download_media(str(target), "clip", f"http://127.0.0.1:{server.server_port}/clip", "video")

    state.update(run=run, partial=partial, final=target / "clip.mp4", runtime=tmp_path)
    try:
        yield state
    finally:
        for response in state["responses"]:
            response.close()
        session.close()
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def assert_private(transfer, content=b"01"):
    assert not transfer["final"].exists()
    assert transfer["partial"].read_bytes() == content
    assert completed_media_records(transfer["runtime"]) == []
    assert transfer["responses"][-1].raw.closed


def test_partial_206_is_not_published_until_resource_total_is_reached(transfer):
    with pytest.raises(RuntimeError):
        transfer["run"]({"Content-Range": "bytes 2-4/10", "Content-Length": "3"}, b"234")
    assert_private(transfer, b"01234")
    assert transfer["ranges"] == ["bytes=2-"]

    transfer["run"]({"Content-Range": "bytes 5-9/10", "Content-Length": "5"}, b"56789")
    assert transfer["final"].read_bytes() == b"0123456789"
    assert not transfer["partial"].exists()
    records = completed_media_records(transfer["runtime"])
    assert [(Path(item["path"]), item["size"]) for item in records] == [(transfer["final"], 10)]
    assert transfer["ranges"] == ["bytes=2-", "bytes=5-"]
    assert all(response.raw.closed for response in transfer["responses"])


def test_complete_chunked_206_uses_content_range_without_content_length(transfer):
    transfer["run"]({"Content-Range": "bytes 2-9/10"}, b"23456789")
    assert transfer["final"].read_bytes() == b"0123456789"
    assert not transfer["partial"].exists()
    assert completed_media_records(transfer["runtime"])[0]["size"] == 10
    assert transfer["responses"][0].raw.closed


def test_200_ignoring_range_restarts_the_partial_file(transfer):
    transfer["run"]({"Content-Length": "10"}, b"0123456789", status=200)
    assert transfer["ranges"] == ["bytes=2-"]
    assert transfer["final"].read_bytes() == b"0123456789"
    assert completed_media_records(transfer["runtime"])[0]["size"] == 10
    assert transfer["responses"][0].raw.closed


@pytest.mark.parametrize("content_range", [
    None, "garbage", "bytes 0-2/10", "bytes 3-5/10", "bytes 2-1/10",
    "bytes 2-10/10", "bytes 2-4/*", "items 2-4/10",
])
def test_invalid_206_range_cannot_change_existing_partial(transfer, content_range):
    headers = {"Content-Length": "3"}
    if content_range is not None:
        headers["Content-Range"] = content_range
    with pytest.raises(RuntimeError):
        transfer["run"](headers, b"234")
    assert_private(transfer)


def test_206_content_length_must_match_declared_range_before_append(transfer):
    with pytest.raises(RuntimeError):
        transfer["run"]({"Content-Range": "bytes 2-4/10", "Content-Length": "4"}, b"2345")
    assert_private(transfer)


@pytest.mark.parametrize("body", [b"23", b"23456"])
def test_206_chunked_body_length_mismatch_restores_existing_partial(transfer, body):
    with pytest.raises(RuntimeError):
        transfer["run"]({"Content-Range": "bytes 2-4/10"}, body)
    assert_private(transfer)


def test_range_total_over_limit_is_rejected_before_append(transfer, monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_MAX_VIDEO_BYTES", "9")
    with pytest.raises(RuntimeError):
        transfer["run"]({"Content-Range": "bytes 2-4/10", "Content-Length": "3"}, b"234")
    assert_private(transfer)


def test_200_declared_size_over_limit_preserves_existing_partial(transfer, monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_MAX_VIDEO_BYTES", "9")
    with pytest.raises(RuntimeError):
        transfer["run"]({"Content-Length": "10"}, b"0123456789", status=200)
    assert_private(transfer)


def test_200_chunked_stream_still_enforces_size_limit(transfer, monkeypatch):
    monkeypatch.setenv("DOUYIN_GET_MAX_VIDEO_BYTES", "9")
    with pytest.raises(RuntimeError):
        transfer["run"]({}, b"0123456789", status=200)
    assert not transfer["final"].exists()
    assert not transfer["partial"].exists()
    assert completed_media_records(transfer["runtime"]) == []
    assert transfer["responses"][0].raw.closed


def test_http_error_closes_response_without_changing_existing_partial(transfer):
    with pytest.raises(requests.HTTPError):
        transfer["run"]({"Content-Length": "3"}, b"bad", status=403)
    assert_private(transfer)
