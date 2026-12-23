from __future__ import annotations

from types import SimpleNamespace

from main import safe_output_filename
from utils.data_util import norm_str
from utils.filename_safety import safe_component, safe_filename


def test_path_syntax_and_reserved_names_are_neutralized():
    assert "/" not in safe_component("../..\\etc/passwd")
    assert "\\" not in safe_component("../..\\etc/passwd")
    assert safe_component("CON") == "_CON"
    assert safe_component("NUL.txt") == "_NUL.txt"
    assert safe_component("...") == "未命名"


def test_unicode_spaces_and_length_are_kept_readable():
    assert safe_component("海边 散步：第1集") == "海边 散步_第1集"
    assert safe_component("😀表情") == "😀表情"
    assert len(safe_component("长" * 200, max_length=40)) == 40


def test_filename_keeps_extension_when_truncated():
    name = safe_filename("标题" * 100 + ".mp4", max_length=30)
    assert name.endswith(".mp4")
    assert len(name) <= 30
    assert safe_filename("a/b.mp4") == "a_b.mp4"


def test_legacy_helpers_now_share_the_same_rules():
    assert norm_str("a b/c") == "a b_c"
    assert norm_str("../../outside\\report") == "outside_report"
    assert safe_output_filename("../../outside\\report") == "outside_report"
    assert safe_output_filename("CON") == "_CON"


def test_transcribe_download_name_uses_title_and_short_id():
    from api.transcribe import _transcribe_export_filename

    task = SimpleNamespace(task_id="t_20260813T185514Z_db8de216a6a3",
                           source={"display_name": "海边 散步：第1集.mp4"})
    name = _transcribe_export_filename(task, "md")
    assert name.endswith("_e216a6a3.md")
    assert name.startswith("海边 散步_第1集")
    assert "transcript" not in name


def test_transcribe_download_name_strips_known_media_suffix():
    from api.transcribe import _transcribe_export_filename

    task = SimpleNamespace(task_id="t_20260813T185514Z_db8de216a6a3",
                           source={"display_name": "video.mp4"})
    assert _transcribe_export_filename(task, "srt") == "video_e216a6a3.srt"
