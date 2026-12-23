# coding: utf-8
"""楼中楼导出的等价属性测试：优化后的索引实现必须与原始递归逐行一致。"""

from __future__ import annotations

from hypothesis import given, settings, strategies as st

from services.collect.thread_export import build_thread_rows


def _reference_build_thread_rows(comments: list[dict], replies: list[dict]) -> list[dict]:
    """优化前的实现，逐行保留作为对照。"""
    comments = sorted(comments, key=lambda c: int(c.get("create_time") or 0))
    comment_ids = {str(c.get("cid") or "") for c in comments}

    grouped: dict[str, list[dict]] = {}
    orphans: list[dict] = []
    for r in replies:
        key = str(r.get("comment_id") or "")
        if not key or key not in comment_ids:
            fallback = str(r.get("cid") or "")
            key = fallback if fallback in comment_ids else ""
        if key:
            grouped.setdefault(key, []).append(r)
        else:
            orphans.append(r)
    for group in grouped.values():
        group.sort(key=lambda r: int(r.get("create_time") or 0))
    orphans.sort(key=lambda r: int(r.get("create_time") or 0))

    rows: list[dict] = []

    def _push(level: int, kind: str, data: dict, replied_to: str, comment_of: str) -> None:
        text = str(data.get("text") or "").strip()
        rows.append({
            "层级": level,
            "类型": kind,
            "用户昵称": str(data.get("user_nickname") or "").strip(),
            "内容": "  " * level + text,
            "被回复人": replied_to,
            "点赞": int(data.get("digg_count") or 0),
            "回复数": int(data.get("reply_comment_total") or 0),
            "发布时间": _format_time(data.get("create_time")),
            "所属评论ID": comment_of,
            "ID": str(data.get("cid") or "").strip(),
            "回复目标ID": str(data.get("reply_to_reply_id") or "").strip() if kind == "回复" else "",
        })

    def _emit_reply_tree(group: list[dict], comment_of: str, fallback_replied_to: str) -> None:
        direct = [r for r in group if str(r.get("reply_to_reply_id") or "0") in ("0", "")]
        nested = [r for r in group if str(r.get("reply_to_reply_id") or "0") not in ("0", "")]
        handled: set[str] = set()

        def _push_nested(parent: dict, level: int) -> None:
            parent_cid = str(parent.get("cid") or "")
            children = []
            for n in nested:
                child_cid = str(n.get("cid") or "")
                if str(n.get("reply_to_reply_id")) != parent_cid or child_cid in handled:
                    continue
                if any(str(existing.get("cid") or "") == child_cid for existing in children):
                    continue
                children.append(n)
            children.sort(key=lambda n: int(n.get("create_time") or 0))
            for child in children:
                _push(level, "回复", child,
                      str(parent.get("user_nickname") or "").strip() or fallback_replied_to, comment_of)
                handled.add(str(child.get("cid")))
                _push_nested(child, level + 1)

        for r in direct:
            cid = str(r.get("cid") or "")
            if cid in handled:
                continue
            _push(1, "回复", r, str(r.get("reply_to_username") or "").strip() or fallback_replied_to, comment_of)
            handled.add(cid)
            _push_nested(r, 2)
        for r in nested:
            if str(r.get("cid")) not in handled:
                _push(1, "回复", r, str(r.get("reply_to_username") or "").strip() or fallback_replied_to, comment_of)
                handled.add(str(r.get("cid")))
                _push_nested(r, 2)

    for comment in comments:
        cid = str(comment.get("cid") or "")
        _push(0, "评论", comment, "", cid)
        _emit_reply_tree(grouped.get(cid, []), cid, str(comment.get("user_nickname") or "").strip() or "评论者")

    if orphans:
        _emit_reply_tree(orphans, "", "评论者")

    return rows


def _format_time(ts) -> str:
    import datetime

    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return ""


_names = st.sampled_from(["甲", "乙", "丙", "评论者"])
_cids = st.integers(min_value=0, max_value=12).map(str)


def _comment_strategy():
    return st.fixed_dictionaries({
        "cid": _cids,
        "text": st.text(max_size=10),
        "user_nickname": _names,
        "digg_count": st.integers(min_value=0, max_value=100),
        "reply_comment_total": st.integers(min_value=0, max_value=10),
        "create_time": st.integers(min_value=0, max_value=10),
    })


def _reply_strategy():
    return st.fixed_dictionaries({
        "cid": _cids,
        "comment_id": st.one_of(_cids, st.just("0"), st.just("")),
        "reply_to_reply_id": st.one_of(_cids, st.just("0"), st.just("")),
        "text": st.text(max_size=10),
        "user_nickname": _names,
        "reply_to_username": st.one_of(_names, st.just("")),
        "digg_count": st.integers(min_value=0, max_value=100),
        "create_time": st.integers(min_value=0, max_value=10),
    })


@settings(max_examples=200, deadline=None)
@given(
    comments=st.lists(_comment_strategy(), max_size=10),
    replies=st.lists(_reply_strategy(), max_size=15),
)
def test_optimized_thread_rows_match_reference(comments, replies):
    assert build_thread_rows(comments, replies) == _reference_build_thread_rows(comments, replies)


def test_deep_reply_chain_does_not_recurse():
    comments = [{"cid": "root", "text": "根", "user_nickname": "甲", "create_time": 0}]
    replies = []
    parent = "0"
    for index in range(2000):
        replies.append({
            "cid": f"r{index}",
            "comment_id": "root",
            "reply_to_reply_id": parent,
            "text": f"回复{index}",
            "user_nickname": "乙",
            "create_time": index + 1,
        })
        parent = f"r{index}"

    rows = build_thread_rows(comments, replies)

    assert len(rows) == 1 + 2000
    assert rows[1]["层级"] == 1
    assert rows[-1]["层级"] == 2000
