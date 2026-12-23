# coding=utf-8
"""Rule-based live session insights: sentiment, hot topics, evidence clips.

MVP design goals:
- Local, deterministic, no external model dependency
- Every claim carries evidence chat lines
- Explicit confidence and method tags for controllability
"""

from __future__ import annotations

import re
import threading
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
from typing import Any, Iterable


_CHAT_USER_RE = re.compile(r"^(.+?):\s*(.*)$", re.DOTALL)
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,8}|[A-Za-z]{3,16}|\d{2,}")
_EMOJI_RE = re.compile(r"\[[^\]]{1,12}\]")

# Sentiment lexicons (compact, domain-tuned for live chat)
_POS_WORDS = {
    "好看", "漂亮", "漂亮啊", "美", "美女", "帅", "棒", "厉害", "好听", "真好听",
    "爱了", "喜欢", "支持", "加油", "太强", "绝了", "绝绝子", "牛", "牛逼", "真好",
    "舒服", "可爱", "心动", "耶", "哇塞", "哈哈", "哈哈哈", "笑死", "有趣", "精彩",
    "太美", "气质", "温柔", "甜", "赞", "好耶", "冲", "yyds", "永远的神", "真会玩",
    "投入", "努力", "成长", "王妃", "身材", "腿", "白", "性感", "独特",
    # v2: 直播弹幕高频口语
    "666", "上头", "泪目", "awsl", "燃", "稳", "妙", "排面", "爷青回", "超神",
    "好听哭", "神仙", "圆梦", "泪奔", "治愈",
}
_NEG_WORDS = {
    "难看", "丑", "差", "烂", "垃圾", "无聊", "假", "骗", "坑", "举报",
    "恶心", "讨厌", "滚", "闭嘴", "吵", "尴尬", "失望", "退", "下播", "别播",
    "骗人", "套路", "下套", "坑了", "投诉", "举报了", "难看死", "虚伪", "装",
    "未成年", "低俗", "恶心人", "假唱", "假的", "离谱",
    # v2: 直播弹幕高频口语
    "下头", "拉胯", "翻车", "麻了", "栓q", "栓Q", "emo", "塑料", "划水",
    "敷衍", "骗钱", "智商税", "退钱", "取关", "塌房", "踩雷",
}
_POS_EMOJI = {"[赞]", "[鼓掌]", "[爱心]", "[比心]", "[玫瑰]", "[色]", "[看]", "[捂脸]"}
_NEG_EMOJI = {"[吐]", "[裂开]", "[弱]", "[打脸]", "[抠鼻]", "[发怒]"}

# v2: 语境修饰——否定词翻转极性,程度副词加权(情感词前 1-3 字窗口)
_NEGATORS = ("没有", "不", "没", "无", "别", "未", "莫", "勿")
_INTENSIFIERS = ("特别", "非常", "十分", "太", "超", "巨", "贼", "真")
_DIMINISHERS = ("有点", "稍微", "略", "稍")

# v2: 低信息/广告弹幕过滤
_REPEAT_CHAR_RE = re.compile(r"([一-龥A-Za-z])\1{2,}")
_AD_RE = re.compile(r"加[vV微]|微信|[vV][xX]|[qQ]{2}|兼职|刷单|返现|返利|代购|加群")
_MAX_PER_USER = 20  # 单用户计入情绪统计的弹幕上限,防刷屏扭曲比例

_INSIGHT_CACHE_LOCK = threading.Lock()
_INSIGHT_FILE_CACHE: dict[str, tuple[int, int, list[dict[str, Any]]]] = {}

_STOPWORDS = {
    "主播", "直播", "直播间", "大家", "真的", "什么", "这个", "那个", "我们", "你们",
    "他们", "不是", "就是", "还是", "可以", "怎么", "一下", "一个", "没有", "自己",
    "知道", "觉得", "现在", "今天", "哈哈", "哈哈哈", "啊啊", "嗯嗯", "哈哈哈哈",
    "来了", "进来", "关注", "点赞", "送给", "谢谢", "老板", "哥哥", "姐姐", "宝子",
    "家人们", "老铁", "刷到", "路过", "看看", "什么时候", "为什么", "是不是",
}

_TOPIC_HINTS = {
    "外貌身材": {"好看", "漂亮", "美", "腿", "身材", "白", "性感", "裙子", "脸", "眼睛", "头发"},
    "才艺表演": {"唱", "好听", "歌", "跳舞", "舞", "乐器", "表演", "投入"},
    "互动玩法": {"连麦", "pk", "PK", "游戏", "抽奖", "福袋", "答题", "点歌"},
    "带货转化": {"多少钱", "链接", "小黄车", "下单", "优惠", "包邮", "库存", "尺码", "怎么买", "价格"},
    "人设争议": {"假", "坑", "套路", "公司", "传媒", "举报", "下套", "骗人", "未成年"},
    "氛围支持": {"加油", "支持", "冲", "爱了", "喜欢", "关注", "打call", "yyds"},
}


def _parse_ts(value: str) -> datetime | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        # 2026-07-25T12:30:05.157050+08:00; naive timestamps are treated as UTC
        # so mixed aware/naive records remain comparable and deterministic.
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except ValueError:
        return None


def extract_chat_text(content: str) -> tuple[str, str]:
    """Return (user, text) from `昵称: 内容` chat lines."""
    raw = (content or "").strip()
    match = _CHAT_USER_RE.match(raw)
    if not match:
        return "", raw
    return match.group(1).strip(), match.group(2).strip()


def _is_spam_text(text: str) -> bool:
    """低信息/广告弹幕:纯表情、重复单字(≤2 字)、广告引流模式。"""
    stripped = (text or "").strip()
    if not stripped:
        return True
    if not _EMOJI_RE.sub("", stripped).strip():
        return True
    if len(stripped) <= 2 and len(set(stripped)) == 1:
        return True
    return bool(_AD_RE.search(stripped))


def score_sentiment(text: str) -> tuple[str, float, str]:
    """Return (label, confidence, method). Labels: positive/neutral/negative.

    v2:否定词窗口翻转极性(不差→正/不好看→负),程度副词加权,
    叠字/感叹号强化占优一侧;method 区分 empty/no_hit/lexicon_v2。
    """
    if not text:
        return "neutral", 0.2, "empty"

    pos = 0.0
    neg = 0.0
    hits: list[str] = []

    def _accumulate(word: str, base: str) -> None:
        nonlocal pos, neg
        start = text.find(word)
        prefix = text[max(0, start - 3):start]
        weight = 1.0
        if any(d in prefix for d in _DIMINISHERS):
            weight *= 0.5
        if any(iw in prefix for iw in _INTENSIFIERS):
            weight *= 1.5
        negated = any(n in prefix for n in _NEGATORS)
        if negated:
            hits.append(f"!{word}")
            if base == "+":
                neg += weight
            else:
                pos += weight
        else:
            hits.append(f"{base}{word}")
            if base == "+":
                pos += weight
            else:
                neg += weight

    for word in _POS_WORDS:
        if word in text:
            _accumulate(word, "+")
    for word in _NEG_WORDS:
        if word in text:
            _accumulate(word, "-")

    for emoji in _EMOJI_RE.findall(text):
        if emoji in _POS_EMOJI:
            pos += 1
            hits.append(f"+{emoji}")
        elif emoji in _NEG_EMOJI:
            neg += 1
            hits.append(f"-{emoji}")

    # 叠字(哈哈哈/啊啊啊)或连续感叹号:强化占优一侧
    if _REPEAT_CHAR_RE.search(text) or text.count("!") + text.count("！") >= 2:
        if pos > neg and pos > 0:
            pos += 0.5
        elif neg > pos and neg > 0:
            neg += 0.5

    if pos == 0 and neg == 0:
        return "neutral", 0.45, "no_hit"
    if pos > neg:
        conf = min(0.95, 0.55 + 0.12 * (pos - neg) + 0.05 * pos)
        return "positive", round(conf, 2), "lexicon_v2"
    if neg > pos:
        conf = min(0.95, 0.55 + 0.12 * (neg - pos) + 0.05 * neg)
        return "negative", round(conf, 2), "lexicon_v2"
    return "neutral", 0.5, "lexicon_v2"


def _tokenize(text: str) -> list[str]:
    tokens = []
    for token in _TOKEN_RE.findall(text or ""):
        t = token.strip().lower()
        if not t or t in _STOPWORDS:
            continue
        if t.isdigit() and len(t) < 3:
            continue
        tokens.append(t)
    return tokens


def _topic_for_tokens(tokens: list[str], text: str) -> str | None:
    scores: Counter[str] = Counter()
    blob = text
    for topic, keywords in _TOPIC_HINTS.items():
        for kw in keywords:
            if kw.lower() in blob.lower() or kw in tokens:
                scores[topic] += 1
    if not scores:
        return None
    return scores.most_common(1)[0][0]


def _evidence_item(record: dict[str, Any], user: str, text: str, extra: dict | None = None) -> dict[str, Any]:
    item = {
        "timestamp": record.get("timestamp") or "",
        "message_time": record.get("message_time") or "",
        "user": user,
        "text": text,
        "line": record.get("line") or "",
        "entry_id": record.get("entry_id") or "",
    }
    if extra:
        item.update(extra)
    return item


def analyze_live_records(
    records: Iterable[dict[str, Any]],
    *,
    monitor_id: str | None = None,
    max_evidence: int = 5,
    max_topics: int = 8,
    max_timeline_points: int = 60,
) -> dict[str, Any]:
    """Analyze durable live log records into a review-ready insight payload."""
    rows = [r for r in records if isinstance(r, dict)]
    row_timestamps = [
        (raw, _parse_ts(str(raw.get("timestamp") or "")))
        for raw in rows
    ]
    valid_timestamps = [ts for _, ts in row_timestamps if ts is not None]
    origin_ts = min(
        valid_timestamps,
        key=lambda value: value.astimezone(timezone.utc),
    ) if valid_timestamps else None
    origin_utc = origin_ts.astimezone(timezone.utc) if origin_ts else None

    total = 0
    by_action: Counter[str] = Counter()
    chat_total = 0
    sentiment_counts = Counter({"positive": 0, "neutral": 0, "negative": 0})
    timeline: dict[int | str, Counter[str]] = defaultdict(
        lambda: Counter({"positive": 0, "neutral": 0, "negative": 0, "chat": 0})
    )
    timeline_starts: dict[int, datetime] = {}
    token_counter: Counter[str] = Counter()
    topic_counter: Counter[str] = Counter()
    topic_evidence: dict[str, list[dict]] = defaultdict(list)
    keyword_evidence: dict[str, list[dict]] = defaultdict(list)
    sentiment_evidence: dict[str, list[dict]] = {"positive": [], "neutral": [], "negative": []}
    gift_counter: Counter[str] = Counter()
    gift_units = 0
    like_units = 0
    event_categories: Counter[str] = Counter()

    room_names: Counter[str] = Counter()
    monitor_ids: Counter[str] = Counter()
    low_conf = 0
    labeled = 0
    lexicon_hits = 0
    spam_filtered = 0
    empty_text_count = 0
    ad_filtered_count = 0
    duplicate_count = 0
    per_user_cap_count = 0
    other_filtered_count = 0
    invalid_timestamp_count = sum(
        1 for raw, ts in row_timestamps
        if str(raw.get("timestamp") or "").strip() and ts is None
    )
    missing_timestamp_count = sum(
        1 for raw, ts in row_timestamps
        if not str(raw.get("timestamp") or "").strip() and ts is None
    )
    seen_chat: set[tuple[str, str]] = set()
    user_counts: Counter[str] = Counter()

    for raw, ts in row_timestamps:
        if not isinstance(raw, dict):
            continue
        total += 1
        action = str(raw.get("message_action") or "")
        content = str(raw.get("message_content") or "")
        by_action[action or "未知"] += 1
        event_categories[{
            "消息": "chat_events",
            "点赞": "engagement_events",
            "关注": "engagement_events",
            "分享": "engagement_events",
            "礼物": "engagement_events",
            "语音": "transcript_events",
            "商品": "product_events",
        }.get(action, "system_events")] += 1
        mid = str(raw.get("monitor_id") or "")
        room = str(raw.get("room_name") or "")
        if mid:
            monitor_ids[mid] += 1
        if room:
            room_names[room] += 1

        if action == "点赞":
            like_match = re.search(r"点赞了\s+(\d+)\s*次", content)
            like_units += int(like_match.group(1)) if like_match else 1

        if action == "礼物":
            # "用户 送给  玫瑰 x 1"
            gift_name = content
            m = re.search(r"送给\s+(.+?)\s+x\s+(\d+)", content)
            if m:
                gift_name = m.group(1).strip()
                gift_units += int(m.group(2))
            else:
                gift_units += 1
            if gift_name:
                gift_counter[gift_name] += 1
            continue

        if action != "消息":
            continue

        chat_total += 1
        # New durable logs store the sender separately.  Older JSONL files only
        # have the legacy "nickname: text" content, so keep that as a fallback.
        legacy_user, text = extract_chat_text(content)
        user = str(raw.get("viewer_nickname") or "").strip() or legacy_user
        if not text:
            empty_text_count += 1
            continue

        # v2: 垃圾/刷屏过滤——广告引流、纯表情、重复单字直接排除;
        # 同用户同内容只计首次;单用户情绪计数设上限,防刷屏扭曲比例
        if _is_spam_text(text):
            spam_filtered += 1
            if _AD_RE.search(text):
                ad_filtered_count += 1
            else:
                other_filtered_count += 1
            continue
        dedup_key = (user, " ".join(text.split()).lower())
        if dedup_key in seen_chat:
            spam_filtered += 1
            duplicate_count += 1
            continue
        seen_chat.add(dedup_key)
        if user_counts[user] >= _MAX_PER_USER:
            spam_filtered += 1
            per_user_cap_count += 1
            continue
        user_counts[user] += 1

        label, conf, method = score_sentiment(text)
        sentiment_counts[label] += 1
        labeled += 1
        if method == "lexicon_v2":
            lexicon_hits += 1
        if conf < 0.55:
            low_conf += 1

        if ts is None or origin_utc is None:
            bucket: int | str = "unknown"
        else:
            elapsed_seconds = (
                ts.astimezone(timezone.utc) - origin_utc
            ).total_seconds()
            bucket = max(0, int(elapsed_seconds // 60))
            previous_start = timeline_starts.get(bucket)
            if previous_start is None or ts < previous_start:
                timeline_starts[bucket] = ts
        timeline[bucket][label] += 1
        timeline[bucket]["chat"] += 1

        if len(sentiment_evidence[label]) < max_evidence:
            sentiment_evidence[label].append(
                _evidence_item(raw, user, text, {"sentiment": label, "confidence": conf, "method": method})
            )

        tokens = _tokenize(text)
        for tok in tokens:
            token_counter[tok] += 1
            if len(keyword_evidence[tok]) < max_evidence:
                keyword_evidence[tok].append(_evidence_item(raw, user, text, {"topic": tok}))

        topic = _topic_for_tokens(tokens, text)
        if topic:
            topic_counter[topic] += 1
            if len(topic_evidence[topic]) < max_evidence:
                topic_evidence[topic].append(_evidence_item(raw, user, text, {"topic": topic}))

    # Build a complete chronological timeline first. Peak detection uses this
    # data; chart output is aggregated separately and never exceeds the cap.
    numeric_minutes = sorted(k for k in timeline if isinstance(k, int))
    timeline_gap_filled = 0
    # Keep zero-chat minutes so a quiet gap is visible instead of looking like
    # a continuous burst. Bound the expansion for malformed multi-day logs.
    if numeric_minutes:
        first_minute, last_minute = numeric_minutes[0], numeric_minutes[-1]
        span = last_minute - first_minute + 1
        if span <= 100_000:
            for minute in range(first_minute, last_minute + 1):
                if minute not in timeline:
                    timeline[minute]  # materialize the zero counter
                    timeline_starts[minute] = origin_utc + timedelta(minutes=minute)
                    timeline_gap_filled += 1
            numeric_minutes = list(range(first_minute, last_minute + 1))
    ordered_minutes: list[int | str] = numeric_minutes + (
        ["unknown"] if "unknown" in timeline else []
    )

    def _timeline_entry(minute: int | str, counts: Counter[str]) -> dict[str, Any]:
        if minute == "unknown":
            display = "unknown"
            minute_start = ""
            elapsed = None
        else:
            start = timeline_starts[minute]
            display = start.strftime("%Y-%m-%d %H:%M")
            minute_start = start.isoformat()
            elapsed = minute
        return {
            "minute": display,
            "minute_start": minute_start,
            "elapsed_minute": elapsed,
            "positive": int(counts["positive"]),
            "neutral": int(counts["neutral"]),
            "negative": int(counts["negative"]),
            "chat": int(counts["chat"]),
        }

    full_timeline = [_timeline_entry(minute, timeline[minute]) for minute in ordered_minutes]
    max_points = max(1, int(max_timeline_points))
    numeric_entries = full_timeline[:len(numeric_minutes)]
    unknown_entry = full_timeline[-1] if "unknown" in timeline else None

    def _merge_timeline_group(group: list[dict[str, Any]]) -> dict[str, Any]:
        if len(group) == 1:
            return group[0]
        merged = {
            "minute": f"{group[0]['minute']} - {group[-1]['minute']}",
            "minute_start": group[0]["minute_start"],
            "minute_end": group[-1]["minute_start"],
            "elapsed_minute": group[0]["elapsed_minute"],
            "elapsed_minute_end": group[-1]["elapsed_minute"],
            "positive": 0,
            "neutral": 0,
            "negative": 0,
            "chat": 0,
        }
        for item in group:
            for key in ("positive", "neutral", "negative", "chat"):
                merged[key] += int(item[key])
        return merged

    numeric_cap = max_points - (1 if unknown_entry else 0)
    if numeric_entries and len(numeric_entries) > max(1, numeric_cap):
        numeric_cap = max(1, numeric_cap)
        chunk_size = (len(numeric_entries) + numeric_cap - 1) // numeric_cap
        sentiment_timeline = [
            _merge_timeline_group(numeric_entries[i:i + chunk_size])
            for i in range(0, len(numeric_entries), chunk_size)
        ]
    else:
        sentiment_timeline = list(numeric_entries)
    if unknown_entry and len(sentiment_timeline) < max_points:
        sentiment_timeline.append(unknown_entry)
    sentiment_timeline = sentiment_timeline[:max_points]

    # Topics: prefer semantic buckets, fall back to raw keywords
    topics: list[dict[str, Any]] = []
    for name, count in topic_counter.most_common(max_topics):
        topics.append({
            "name": name,
            "count": int(count),
            "kind": "theme",
            "evidence": topic_evidence.get(name, [])[:max_evidence],
        })

    if len(topics) < 3:
        for word, count in token_counter.most_common(30):
            if any(t["name"] == word for t in topics):
                continue
            # skip pure sentiment words already covered
            if word in _POS_WORDS or word in _NEG_WORDS:
                continue
            topics.append({
                "name": word,
                "count": int(count),
                "kind": "keyword",
                "evidence": keyword_evidence.get(word, [])[:max_evidence],
            })
            if len(topics) >= max_topics:
                break

    pos = sentiment_counts["positive"]
    neu = sentiment_counts["neutral"]
    neg = sentiment_counts["negative"]
    denom = max(1, pos + neu + neg)

    # v2: 置信度 = 样本量 + 词典覆盖率 + 低置信占比(替代原纯样本量阶梯)
    coverage = lexicon_hits / max(1, labeled)
    volume = min(1.0, labeled / 100)
    effective_rate = labeled / max(1, chat_total)
    timestamp_quality = 1.0 - min(1.0, (invalid_timestamp_count + missing_timestamp_count) / max(1, total))
    overall_conf = 0.35 + 0.30 * volume + 0.25 * coverage
    if labeled:
        overall_conf += 0.05 * (1 - low_conf / max(1, labeled))
    overall_conf *= 0.75 + 0.25 * effective_rate
    overall_conf *= 0.85 + 0.15 * timestamp_quality
    session_purity = 1.0 if monitor_id or len(monitor_ids) <= 1 else 0.85
    if len(monitor_ids) > 1 and not monitor_id:
        overall_conf *= 0.85
    overall_conf = min(0.92, overall_conf)
    confidence_components = {
        "sample_volume": round(volume, 3),
        "lexicon_coverage": round(coverage, 3),
        "effective_rate": round(effective_rate, 3),
        "timestamp_quality": round(timestamp_quality, 3),
        "session_purity": round(session_purity, 3),
        "low_confidence_rate": round(low_conf / max(1, labeled), 3) if labeled else 0.0,
    }

    # Simple narrative (template, no LLM) with evidence-backed claims only
    highlights: list[str] = []
    if labeled == 0:
        highlights.append("本场暂无弹幕样本，无法生成情绪与话题洞察。")
    else:
        counts_by_label = {"positive": pos, "neutral": neu, "negative": neg}
        max_count = max(counts_by_label.values())
        winners = [label for label, count in counts_by_label.items() if count == max_count]
        if len(winners) > 1:
            label_zh = "两极分化" if set(winners) == {"positive", "negative"} else "均衡"
        else:
            label_zh = {"positive": "偏正向", "neutral": "偏中性", "negative": "偏负向"}[winners[0]]
        highlights.append(
            f"弹幕情绪整体{label_zh}（正 {pos / denom:.0%} / 中 {neu / denom:.0%} / 负 {neg / denom:.0%}，基于 {chat_total} 条弹幕）。"
        )
        if topics:
            top_names = "、".join(t["name"] for t in topics[:3])
            highlights.append(f"高频话题/关键词：{top_names}。")
        if gift_counter:
            gname, gcount = gift_counter.most_common(1)[0]
            highlights.append(f"礼物侧最常见：{gname}（{gcount} 次记录）。")
        # Spike detection runs on the complete minute set, not chart buckets.
        spike = None
        for minute in numeric_minutes:
            c = timeline[minute]
            chats = int(c["chat"])
            if chats < 5:
                continue
            ratio = int(c["negative"]) / chats
            if ratio >= 0.35 and (spike is None or ratio > spike[1]):
                spike = (minute, ratio, int(c["negative"]), chats)
        if spike:
            spike_label = timeline_starts[spike[0]].strftime("%Y-%m-%d %H:%M")
            highlights.append(
                f"{spike_label} 附近负向弹幕升高（约 {spike[1]:.0%}，{spike[2]}/{spike[3]}），建议回看该时段。"
            )

    resolved_monitor = monitor_id or (monitor_ids.most_common(1)[0][0] if monitor_ids else "")
    resolved_room = room_names.most_common(1)[0][0] if room_names else ""
    first_dt = min(valid_timestamps, key=lambda value: value.astimezone(timezone.utc)) if valid_timestamps else None
    last_dt = max(valid_timestamps, key=lambda value: value.astimezone(timezone.utc)) if valid_timestamps else None
    filtered_chat_count = empty_text_count + spam_filtered

    # v2: 互动信号单列(点赞/关注/分享/礼物),不混入弹幕文本情绪
    gift_top = gift_counter.most_common(1)[0] if gift_counter else None
    engagement = {
        "likes": int(by_action.get("点赞", 0)),
        "like_units": like_units,
        "follows": int(by_action.get("关注", 0)),
        "shares": int(by_action.get("分享", 0)),
        "gifts": int(by_action.get("礼物", 0)),
        "gift_units": gift_units,
        "gift_value": None,
        "gift_value_available": False,
        "gift_top": {"name": gift_top[0], "count": int(gift_top[1])} if gift_top else None,
    }
    if 0 < chat_total < 20:
        eng_total = engagement["likes"] + engagement["follows"] + engagement["gifts"]
        if eng_total >= 50:
            highlights.append(
                f"弹幕样本较少（{chat_total} 条），但互动活跃（点赞 {engagement['likes']} / "
                f"关注 {engagement['follows']} / 礼物 {engagement['gifts']}），氛围偏正向。"
            )

    return {
        "monitor_id": resolved_monitor,
        "monitor_ids": sorted(monitor_ids),
        "aggregate": not monitor_id and len(monitor_ids) > 1,
        "room_name": resolved_room,
        "method": "rule_lexicon_v2",
        "sentiment_overall": label_zh if labeled else "暂无样本",
        "confidence": round(overall_conf, 2),
        "confidence_label": "高" if overall_conf >= 0.75 else ("中" if overall_conf >= 0.55 else "低"),
        "confidence_components": confidence_components,
        "sample": {
            "total_events": total,
            "chat_count": chat_total,
            "gift_events": int(by_action.get("礼物", 0)),
            "enter_events": int(by_action.get("进入", 0)),
            "like_events": int(by_action.get("点赞", 0)),
            "follow_events": int(by_action.get("关注", 0)),
            "by_action": dict(by_action.most_common()),
            "chat_events": int(event_categories["chat_events"]),
            "engagement_events": int(event_categories["engagement_events"]),
            "transcript_events": int(event_categories["transcript_events"]),
            "product_events": int(event_categories["product_events"]),
            "system_events": int(event_categories["system_events"]),
            "time_start": first_dt.isoformat() if first_dt else "",
            "time_end": last_dt.isoformat() if last_dt else "",
            "low_confidence_chat_ratio": round(low_conf / max(1, labeled), 3) if labeled else 0.0,
            "effective_rate": round(effective_rate, 3),
            "timestamp_quality": round(timestamp_quality, 3),
            "spam_filtered": spam_filtered,
            "raw_chat_count": chat_total,
            "analyzed_chat_count": labeled,
            "empty_text_count": empty_text_count,
            "ad_filtered_count": ad_filtered_count,
            "duplicate_count": duplicate_count,
            "per_user_cap_count": per_user_cap_count,
            "other_filtered_count": other_filtered_count,
            "filtered_chat_count": filtered_chat_count,
            "timeline_gap_filled": timeline_gap_filled,
            "invalid_timestamp_count": invalid_timestamp_count,
            "missing_timestamp_count": missing_timestamp_count,
        },
        "sentiment": {
            "positive": pos,
            "neutral": neu,
            "negative": neg,
            "positive_ratio": round(pos / denom, 3),
            "neutral_ratio": round(neu / denom, 3),
            "negative_ratio": round(neg / denom, 3),
            "timeline": sentiment_timeline,
            "evidence": {
                "positive": sentiment_evidence["positive"],
                "negative": sentiment_evidence["negative"],
                "neutral": sentiment_evidence["neutral"][: max(2, max_evidence // 2)],
            },
        },
        "topics": topics,
        "gifts": [{"name": n, "count": int(c)} for n, c in gift_counter.most_common(8)],
        "engagement": engagement,
        "highlights": highlights,
        "limitations": [
            "当前为规则词典分析（含否定词/程度副词/刷屏过滤），不理解反讽与复杂语境。",
            "结论均附证据弹幕；低置信样本不单独展示为强结论。",
            "可选 AI 精析（云端大模型）需手动触发：昵称默认脱敏上传，标注结果不落盘。",
        ],
    }


def _iter_jsonl(path) -> Iterable[dict[str, Any]]:
    """Yield parsed JSONL records from one file; tolerate bad lines and IO errors."""
    import json

    try:
        with path.open("r", encoding="utf-8") as handle:
            for raw_line in handle:
                try:
                    record = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    yield record
    except OSError:
        return


def _load_all_records_for_insights_with_meta(
    paths: Iterable[Path],
    monitor_id: str | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """读取给定日志段并返回 (records, 来源签名)。

    路径发现（活跃注册表 / 磁盘兜底 / 轮转归档展开 / 句柄落盘）由调用方负责：
    本模块只做文件读取、解析与缓存，因此不依赖直播运行时。
    同一路径只读一次，``.tmp`` 临时文件跳过。
    """
    records: list[dict[str, Any]] = []
    source_parts: list[str] = []
    seen: set[Path] = set()
    for path in paths:
        if path in seen or path.name.endswith(".tmp"):
            continue
        seen.add(path)
        try:
            stat = path.stat()
            signature = (int(stat.st_size), int(stat.st_mtime_ns))
        except OSError:
            continue
        source_parts.append(f"{path}:{signature[0]}:{signature[1]}")
        cache_key = str(path)
        with _INSIGHT_CACHE_LOCK:
            cached = _INSIGHT_FILE_CACHE.get(cache_key)
        if cached and cached[:2] == signature:
            parsed_records = cached[2]
        else:
            parsed_records = list(_iter_jsonl(path))
            with _INSIGHT_CACHE_LOCK:
                _INSIGHT_FILE_CACHE[cache_key] = (signature[0], signature[1], parsed_records)
        records.extend(parsed_records)
    if monitor_id:
        records = [r for r in records if str(r.get("monitor_id") or "") in ("", monitor_id)]
    source_signature = hashlib.sha1(
        "\n".join(sorted(source_parts)).encode("utf-8")
    ).hexdigest()
    return records, source_signature


def _select_insight_window(records: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    def _sort_key(record: dict[str, Any]) -> tuple[int, float | str, str]:
        raw = str(record.get("timestamp") or "")
        parsed = _parse_ts(raw)
        if parsed is not None:
            return (0, parsed.astimezone(timezone.utc).timestamp(), str(record.get("entry_id") or ""))
        return (1, raw, str(record.get("entry_id") or ""))

    records.sort(key=_sort_key)
    return records[-max(1, int(limit)):]


def load_records_for_insights_with_meta(
    paths: Iterable[Path],
    limit: int = 20000,
    monitor_id: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load the insight window and expose truncation metadata.

    ``paths`` 由调用方按活跃注册表或磁盘兜底收集；本函数只负责读取窗口与元数据。
    """
    all_records, source_signature = _load_all_records_for_insights_with_meta(paths, monitor_id)
    selected = _select_insight_window(all_records, limit)
    return selected, {
        "total_available": len(all_records),
        "returned_count": len(selected),
        "is_truncated": len(all_records) > max(1, int(limit)),
        "limit": max(1, int(limit)),
        "source_signature": source_signature,
    }
