# coding=utf-8
"""可选的云端 LLM 弹幕精析(手动触发、昵称脱敏、标注不落盘)。

配置(三个环境变量齐备才视为已配置):
- DOUYIN_LLM_BASE_URL  OpenAI 兼容端点,如 https://api.openai.com/v1
- DOUYIN_LLM_API_KEY
- DOUYIN_LLM_MODEL
- DOUYIN_LLM_TIMEOUT_SEC  可选,默认 45

返回标注协议:
- 上传:编号弹幕 ``i. [HH:MM] 打码昵称: 内容``(序号 i 从 1 开始,昵称无条件打码);
- 返回:严格 JSON {"labels":[{"i":1,"label":"pos|neu|neg"}], "summary":{...}};
- labels 按序号回映射,每条标注证据带 ``source="llm:<model>"`` 标记来源,
  与规则证据的 ``method="lexicon_v2"`` 区分;
- 与规则标签不一致的样本进入 disagreements(≤20 条)供人工抽查;
- 标注结果只随响应返回,不写 JSONL/CSV/数据库。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from douyin_get.core.url_safety import validate_public_http_url
from utils.live_compliance import mask_nickname
from utils.live_insights import (
    _parse_ts,
    analyze_live_records,
    extract_chat_text,
    score_sentiment,
)

_MAX_PER_MINUTE = 8
_MAX_LINES = 240
_MAX_CHARS = 6000
_MAX_DISAGREEMENTS = 20
_MAX_EVIDENCE = 100

_LABELS = ("pos", "neu", "neg")
_RULE_TO_SHORT = {"positive": "pos", "neutral": "neu", "negative": "neg"}
_SUMMARY_KEYS = ("sentiment_overall", "sentiment_note", "topics", "highlights", "risks", "suggestions")
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


@dataclass
class LlmConfig:
    base_url: str
    # repr=False：dataclass 自动生成的 repr/str 不再包含密钥，避免异常回溯、
    # 日志或 pytest 断言输出把 API Key 打印出来（字段本身仍可正常读写）。
    api_key: str = field(repr=False)
    model: str
    timeout: float = 45.0
    profile_id: str = ""
    display_name: str = ""


def sample_chat_lines(
    records: list[dict[str, Any]],
    *,
    max_lines: int = _MAX_LINES,
    max_chars: int = _MAX_CHARS,
) -> list[dict[str, Any]]:
    """抽样代表性弹幕并编号。

    规则:每分钟 ≤8 条、(user,text) 去重、优先保留规则词典有命中的行;
    字符预算从最新一侧截断(保留靠后的样本);昵称无条件打码。
    返回 [{i, minute, masked_user, text, rule_label}],i 从 1 开始。
    """
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for idx, record in enumerate(records):
        if str(record.get("message_action") or "") != "消息":
            continue
        legacy_user, text = extract_chat_text(str(record.get("message_content") or ""))
        # Prefer the structured identity in current logs.  Legacy JSONL only
        # contains "nickname: text", which remains supported as a fallback.
        user = str(record.get("viewer_nickname") or "").strip() or legacy_user
        text = " ".join(text.split())
        if not text:
            continue
        key = (user, text.lower())
        if key in seen:
            continue
        seen.add(key)
        label, _, _ = score_sentiment(text)
        parsed_ts = _parse_ts(str(record.get("timestamp") or ""))
        if parsed_ts is not None:
            minute = parsed_ts.strftime("%Y-%m-%d %H:%M")
            minute_start = parsed_ts.isoformat()
        else:
            minute = "unknown"
            minute_start = ""
        candidates.append({
            "order": idx,
            "timestamp": str(record.get("timestamp") or ""),
            "entry_id": str(record.get("entry_id") or ""),
            "minute": minute,
            "minute_start": minute_start,
            "masked_user": mask_nickname(user) or "匿名",
            "text": text,
            "rule_label": label,
            "rule_hit": label != "neutral",
        })

    per_minute: Counter[str] = Counter()
    picked: list[dict[str, Any]] = []
    picked_orders: set[int] = set()

    def _take(row: dict[str, Any]) -> None:
        if (
            row["order"] in picked_orders
            or len(picked) >= max_lines
            or per_minute[row["minute"]] >= _MAX_PER_MINUTE
        ):
            return
        per_minute[row["minute"]] += 1
        picked.append(row)
        picked_orders.add(row["order"])

    # 第一轮按时间分层，每分钟优先保留少量情绪命中。分钟采用等距
    # 选点，保证长场次的早、中、晚都进入候选，而不是从最早分钟开始吃满配额。
    by_minute: dict[str, list[dict[str, Any]]] = {}
    for row in candidates:
        by_minute.setdefault(row["minute"], []).append(row)
    minute_keys = sorted(by_minute, key=lambda value: (value == "unknown", value))
    target_minutes = max(1, max_lines // 2)
    if len(minute_keys) > target_minutes:
        if target_minutes == 1:
            minute_keys = [minute_keys[-1]]
        else:
            indices = {
                round(i * (len(minute_keys) - 1) / (target_minutes - 1))
                for i in range(target_minutes)
            }
            minute_keys = [minute_keys[i] for i in sorted(indices)]
    for minute in minute_keys:
        rows = by_minute[minute]
        selected = [row for row in rows if row["rule_hit"]][:2]
        if len(selected) < 2:
            selected.extend([row for row in rows if not row["rule_hit"]][:2 - len(selected)])
        for row in selected:
            _take(row)
    for row in reversed(candidates):  # 第二轮:规则命中补足,优先较新的记录
        if row["rule_hit"]:
            _take(row)
    for row in reversed(candidates):  # 第三轮:中性补足
        if not row["rule_hit"]:
            _take(row)

    picked.sort(key=lambda r: r["order"])
    line_lengths = [len(row["minute"]) + len(row["masked_user"]) + len(row["text"]) + 8 for row in picked]
    total_chars = sum(line_lengths)
    if total_chars <= max_chars:
        kept = picked
    else:
        # 字符预算也保持时间覆盖：先等距保留候选，再从最长文本开始收缩，
        # 不让“从最新侧截断”把早期和中段全部挤掉。
        average = max(1, total_chars // max(1, len(picked)))
        target = max(1, min(len(picked), max_chars // average))
        indices = {round(i * (len(picked) - 1) / max(1, target - 1)) for i in range(target)}
        kept = [picked[i] for i in sorted(indices)]
        while len(kept) > 1 and sum(
            len(row["minute"]) + len(row["masked_user"]) + len(row["text"]) + 8
            for row in kept
        ) > max_chars:
            kept.pop(max(range(len(kept)), key=lambda i: len(kept[i]["text"])))
        if kept:
            row = kept[0]
            overhead = len(row["minute"]) + len(row["masked_user"]) + 8
            if overhead + len(row["text"]) > max_chars:
                row = dict(row)
                row["text"] = row["text"][:max(1, max_chars - overhead)]
                kept[0] = row

    return [
        {
            "i": n,
            "timestamp": row["timestamp"],
            "entry_id": row["entry_id"],
            "minute": row["minute"],
            "minute_start": row["minute_start"],
            "masked_user": row["masked_user"],
            "text": row["text"],
            "rule_label": row["rule_label"],
        }
        for n, row in enumerate(kept, 1)
    ]


def build_prompt(rule_payload: dict[str, Any], sampled: list[dict[str, Any]]) -> list[dict[str, str]]:
    """组装 chat/completions 消息:system 规定严格 JSON 输出,user 带规则统计与编号弹幕。"""
    sample = rule_payload.get("sample", {})
    sentiment = rule_payload.get("sentiment", {})
    stats = {
        "chat_count": sample.get("chat_count", 0),
        "rule_sentiment_counts": {
            "positive": sentiment.get("positive", 0),
            "neutral": sentiment.get("neutral", 0),
            "negative": sentiment.get("negative", 0),
        },
        "rule_top_topics": [t.get("name", "") for t in rule_payload.get("topics", [])[:5]],
        "engagement": rule_payload.get("engagement", {}),
    }
    lines_text = "\n".join(
        f"{row['i']}. [{row['minute']}] {row['masked_user']}: {row['text']}" for row in sampled
    )
    system = (
        "你是直播弹幕分析专家。输入是编号弹幕样本(昵称已脱敏)与规则统计。"
        "只允许输出一个严格 JSON 对象,不要输出任何解释文字或代码围栏。"
        '格式:{"labels":[{"i":序号,"label":"pos|neu|neg"}],"summary":{'
        '"sentiment_overall":"偏正向|偏中性|偏负向|两极分化",'
        '"sentiment_note":"整体情绪一句话",'
        '"topics":[{"name":"话题","note":"一句说明"}],'
        '"highlights":["要点"],"risks":["风险/争议点"],"suggestions":["给主播的建议"]}}。'
        "labels 必须覆盖输入的每一条弹幕编号;反讽、梗、语境按真实语义判断。"
    )
    user = (
        f"规则统计:{json.dumps(stats, ensure_ascii=False)}\n"
        f"弹幕样本(编号. [时间] 昵称: 内容,昵称已脱敏):\n{lines_text}"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


async def call_llm(config: LlmConfig, messages: list[dict[str, str]]) -> tuple[str, dict[str, Any]]:
    """调用 OpenAI 兼容 chat/completions,返回 (content, usage)。失败抛 httpx 异常。"""
    import httpx

    # 拼接出站地址后统一做 SSRF 校验（拒绝内网/环回/元数据地址）
    url = f"{config.base_url}/chat/completions"
    validate_public_http_url(url)

    payload = {"model": config.model, "messages": messages, "temperature": 0.2}
    headers = {"Authorization": f"Bearer {config.api_key}"}
    async with httpx.AsyncClient(timeout=config.timeout) as client:
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    content = str(data["choices"][0]["message"]["content"])
    usage = data.get("usage") or {}
    return content, usage


def parse_llm_response(content: str) -> tuple[dict[str, Any], bool]:
    """容错解析模型输出:去代码围栏,截取首个 { 到末个 } 做 json.loads。

    返回 (parsed, parse_fallback);失败时 parsed 为 {}、parse_fallback 为 True。
    """
    text = (content or "").strip()
    if text.startswith("```"):
        text = _FENCE_RE.sub("", text).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start:end + 1])
            if isinstance(parsed, dict):
                return parsed, False
        except json.JSONDecodeError:
            pass
    return {}, True


def _whitelist_summary(raw: Any) -> dict[str, Any]:
    """summary 逐字段白名单透传,超长处截断。"""
    summary: dict[str, Any] = {}
    if not isinstance(raw, dict):
        return summary
    for key in _SUMMARY_KEYS:
        value = raw.get(key)
        if key in ("sentiment_overall", "sentiment_note"):
            if isinstance(value, str):
                summary[key] = value[:500]
        elif key == "topics":
            topics = []
            if isinstance(value, list):
                for item in value[:10]:
                    if isinstance(item, dict) and item.get("name"):
                        topics.append({
                            "name": str(item["name"])[:50],
                            "note": str(item.get("note", ""))[:200],
                        })
            summary[key] = topics
        else:
            if isinstance(value, list):
                summary[key] = [str(v)[:300] for v in value[:10] if isinstance(v, (str, int, float))]
    return summary


def build_ai_result(
    sampled: list[dict[str, Any]],
    parsed: dict[str, Any],
    usage: dict[str, Any],
    model: str,
    *,
    monitor_id: str | None,
    parse_fallback: bool,
) -> dict[str, Any]:
    """labels 回映射 + ai_sentiment 重算 + 规则/LLM 分歧清单 + summary 白名单。"""
    by_i: dict[int, str] = {}
    raw_labels = parsed.get("labels")
    if isinstance(raw_labels, list):
        for item in raw_labels:
            if not isinstance(item, dict):
                continue
            try:
                i = int(item.get("i"))
            except (TypeError, ValueError):
                continue
            label = str(item.get("label") or "").strip().lower()
            if i < 1 or label not in _LABELS or i in by_i:
                continue
            by_i[i] = label

    counts: Counter[str] = Counter()
    evidence: list[dict[str, Any]] = []
    disagreements: list[dict[str, Any]] = []
    for row in sampled:
        label = by_i.get(row["i"])
        if label is None:
            continue
        counts[label] += 1
        evidence.append({
            "entry_id": row.get("entry_id", ""),
            "timestamp": row.get("timestamp", ""),
            "minute_start": row.get("minute_start", ""),
            "message_time": row["minute"],
            "masked_user": row["masked_user"],
            "text": row["text"],
            "sentiment": label,
            "source": f"llm:{model}",
        })
        rule_short = _RULE_TO_SHORT.get(row["rule_label"], "neu")
        if rule_short != label and len(disagreements) < _MAX_DISAGREEMENTS:
            disagreements.append({
                "entry_id": row.get("entry_id", ""),
                "text": row["text"],
                "masked_user": row["masked_user"],
                "rule_label": rule_short,
                "llm_label": label,
            })

    labeled_count = sum(counts.values())
    denom = max(1, labeled_count)
    sampled_count = len(sampled)
    parsed_timestamps = [
        _parse_ts(str(row.get("timestamp") or ""))
        for row in sampled
    ]
    parsed_timestamps = [ts for ts in parsed_timestamps if ts is not None]
    return {
        "method": f"llm:{model}",
        "monitor_id": monitor_id or "",
        "sampled_count": sampled_count,
        "labeled_count": labeled_count,
        "label_coverage": round(labeled_count / max(1, sampled_count), 3),
        "sample_window_start": min(parsed_timestamps, key=lambda ts: ts.timestamp()).isoformat() if parsed_timestamps else "",
        "sample_window_end": max(parsed_timestamps, key=lambda ts: ts.timestamp()).isoformat() if parsed_timestamps else "",
        "invalid_timestamp_count": sum(1 for row in sampled if not row.get("minute_start")),
        "nicknames_masked": True,
        "ai_sentiment": {
            "positive": counts["pos"],
            "neutral": counts["neu"],
            "negative": counts["neg"],
            "positive_ratio": round(counts["pos"] / denom, 3),
            "neutral_ratio": round(counts["neu"] / denom, 3),
            "negative_ratio": round(counts["neg"] / denom, 3),
        },
        "disagreements": disagreements,
        "evidence_labeled": evidence[:_MAX_EVIDENCE],
        "summary": _whitelist_summary(parsed.get("summary")),
        "usage": usage,
        "parse_fallback": parse_fallback,
    }


async def generate_ai_insights(
    records: list[dict[str, Any]],
    config: LlmConfig,
    monitor_id: str | None = None,
) -> dict[str, Any]:
    """编排:规则分析 → 抽样脱敏编号 → 调用 → 解析组装。records 为空/无弹幕时 sampled_count 为 0。"""
    rule_payload = analyze_live_records(records, monitor_id=monitor_id)
    sampled = sample_chat_lines(records)
    if not sampled:
        return build_ai_result([], {}, {}, config.model, monitor_id=monitor_id, parse_fallback=False)
    messages = build_prompt(rule_payload, sampled)
    content, usage = await call_llm(config, messages)
    parsed, parse_fallback = parse_llm_response(content)
    result = build_ai_result(
        sampled, parsed, usage, config.model, monitor_id=monitor_id, parse_fallback=parse_fallback
    )
    if parse_fallback:
        # 原文片段回退,便于用户判断是模型异常还是输出格式问题
        result["summary"]["sentiment_note"] = (content or "").strip()[:300] or "模型返回为空"
    return result
