
"""评论/回复的层级（楼中楼）导出：把平铺数据重排为 评论 → 回复 → 回复的回复 树形结构。

纯函数模块，不依赖数据库；输入为 DB 查询结果（comments / replies 行），
输出为树形行（build_thread_rows）或 CSV 文本（thread_rows_to_csv）。

层级规则：
- 评论是根（层级 0），按发布时间升序
- 回复按 comment_id（所属评论 ID）归组；直接回复评论的回复（reply_to_reply_id == 0）
  挂到评论下（层级 1），回复的回复（reply_to_reply_id != 0）挂到对应回复下（层级 2+）
- 存量数据缺少 comment_id（0）或所属评论不在本次数据中时，回复进入"作品级兜底"区
  （层级 1 起，评论 ID 留空），保证不丢数据
"""

from __future__ import annotations

import csv
import io
from datetime import datetime
from typing import Any

# 导出列（固定顺序）
THREAD_COLUMNS = [
    "层级", "类型", "用户昵称", "内容", "被回复人", "点赞", "回复数", "发布时间",
    "所属评论ID", "ID", "回复目标ID",
]

# 回复的回复在内容前加的树形前缀（配合"层级"数字列）
_LEVEL_INDENT = "  "


def _safe_text(value: Any) -> str:
    return str(value or "").strip()


def _format_time(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return ""


def build_thread_rows(comments: list[dict], replies: list[dict]) -> list[dict]:
    """把平铺的评论/回复重排为树形行（每行含层级与展示字段）。"""
    comments = sorted(comments, key=lambda c: int(c.get("create_time") or 0))
    comment_ids = {str(c.get("cid") or "") for c in comments}

    # 回复分组：能匹配到评论的按所属评论（comment_id，兼容旧数据回退 cid），
    # 匹配不到（comment_id=0 或评论缺失）进入作品级兜底组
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
        text = _safe_text(data.get("text"))
        rows.append({
            "层级": level,
            "类型": kind,
            "用户昵称": _safe_text(data.get("user_nickname")),
            "内容": _LEVEL_INDENT * level + text,
            "被回复人": replied_to,
            "点赞": int(data.get("digg_count") or 0),
            "回复数": int(data.get("reply_comment_total") or 0),
            "发布时间": _format_time(data.get("create_time")),
            "所属评论ID": comment_of,
            "ID": _safe_text(data.get("cid")),
            "回复目标ID": _safe_text(data.get("reply_to_reply_id")) if kind == "回复" else "",
        })

    def _emit_reply_tree(group: list[dict], comment_of: str, fallback_replied_to: str) -> None:
        """输出一组回复（直接回复 + 嵌套回复树 + 孤儿嵌套兜底）。

        抖音回复数据中 reply_id 恒为所属评论 ID，楼中楼关联键是
        cid（回复自身 ID）与 reply_to_reply_id（被回复回复的 cid）。
        """
        direct = [r for r in group if str(r.get("reply_to_reply_id") or "0") in ("0", "")]
        nested = [r for r in group if str(r.get("reply_to_reply_id") or "0") not in ("0", "")]
        handled: set[str] = set()

        # 先按父回复建一次索引：旧实现对每个父节点线性扫描整个 nested，
        # 1 万条回复约 1 亿次比较；这里改为 O(n) 分组 + 每组排序。
        children_by_parent: dict[str, list[dict]] = {}
        for item in nested:
            parent_cid = str(item.get("reply_to_reply_id") or "")
            children_by_parent.setdefault(parent_cid, []).append(item)
        for children in children_by_parent.values():
            children.sort(key=lambda n: int(n.get("create_time") or 0))

        def _push_nested(parent: dict, level: int) -> None:
            """迭代式 DFS，保持旧递归实现的「子节点先于其兄弟」顺序。"""
            stack: list[tuple[object, int, dict]] = [
                (iter(children_by_parent.get(str(parent.get("cid") or ""), [])), level, parent)
            ]
            while stack:
                iterator, current_level, current_parent = stack[-1]
                for child in iterator:  # type: ignore[union-attr]
                    child_cid = str(child.get("cid") or "")
                    if child_cid in handled:
                        continue
                    _push(current_level, "回复", child,
                          _safe_text(current_parent.get("user_nickname")) or fallback_replied_to,
                          comment_of)
                    handled.add(child_cid)
                    stack.append((iter(children_by_parent.get(child_cid, [])), current_level + 1, child))
                    break
                else:
                    stack.pop()

        for r in direct:
            cid = str(r.get("cid") or "")
            if cid in handled:
                continue
            _push(1, "回复", r, _safe_text(r.get("reply_to_username")) or fallback_replied_to, comment_of)
            handled.add(cid)
            _push_nested(r, 2)
        # 父回复缺失的嵌套回复：兜底挂到评论/作品级（层级 1）
        for r in nested:
            if str(r.get("cid")) not in handled:
                _push(1, "回复", r, _safe_text(r.get("reply_to_username")) or fallback_replied_to, comment_of)
                handled.add(str(r.get("cid")))
                _push_nested(r, 2)

    for comment in comments:
        cid = str(comment.get("cid") or "")
        _push(0, "评论", comment, "", cid)
        group = grouped.get(cid, [])
        _emit_reply_tree(group, cid, _safe_text(comment.get("user_nickname")) or "评论者")

    # 作品级兜底：所属评论不可知的回复（存量数据无 comment_id 等），不丢数据
    if orphans:
        _emit_reply_tree(orphans, "", "评论者")

    return rows


def _csv_cell(value: Any) -> str:
    """CSV 公式注入防护：前导空白后首字符为 = + - @ 时前置单引号。"""
    text = str(value if value is not None else "")
    if text.lstrip(" \t\r\n")[:1] in {"=", "+", "-", "@"}:
        return "'" + text
    return text


def thread_rows_to_csv(rows: list[dict], columns: list[str] | None = None) -> str:
    """生成 utf-8-sig（Excel 直接打开）CSV 文本，含公式注入防护。"""
    cols = columns or THREAD_COLUMNS

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(cols)
    for row in rows:
        writer.writerow([_csv_cell(row.get(col, "")) for col in cols])
    return "\ufeff" + buffer.getvalue()
