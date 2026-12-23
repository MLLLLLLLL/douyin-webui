"""精转结果合并器：粗转/精转记录融合"""

import bisect
import json
import os
import tempfile
import datetime
from pathlib import Path
from typing import Optional

from loguru import logger

from .base import TranscriptSegment

_IOU_MIN = 0.3


class _IntervalIndex:
    """按起点排序、以区间最大终点增广的静态索引。

    查询只返回与目标区间有交集的候选。IoU 阈值 0.3 的匹配必然有交集
    （无交集时 IoU 恒为 0），因此只扫描交集候选与全量扫描等价。
    """

    def __init__(self, intervals: list[tuple[float, float]]):
        order = sorted(range(len(intervals)), key=lambda i: intervals[i][0])
        self._order = order
        self._starts = [intervals[i][0] for i in order]
        size = 1
        while size < len(order):
            size <<= 1
        self._size = size
        self._max_end = [float("-inf")] * (2 * size)
        for pos, original in enumerate(order):
            self._max_end[size + pos] = intervals[original][1]
        for node in range(size - 1, 0, -1):
            self._max_end[node] = max(self._max_end[node * 2], self._max_end[node * 2 + 1])

    def overlapping(self, start: float, end: float) -> list[int]:
        limit = bisect.bisect_right(self._starts, end)
        if limit == 0:
            return []
        found: list[int] = []
        stack = [(1, 0, self._size)]
        while stack:
            node, lo, hi = stack.pop()
            if lo >= limit or self._max_end[node] <= start:
                continue
            if hi - lo == 1:
                found.append(self._order[lo])
                continue
            mid = (lo + hi) // 2
            stack.append((node * 2 + 1, mid, hi))
            stack.append((node * 2, lo, mid))
        return found


class TranscriptMerger:
    """将精转高精度结果合并到粗转 JSONL 中"""

    @staticmethod
    def iou(a: tuple[float, float], b: tuple[float, float]) -> float:
        """计算两个时间区间 [start, end] 的 IoU"""
        inter_start = max(a[0], b[0])
        inter_end = min(a[1], b[1])
        inter = max(0, inter_end - inter_start)
        union = max(a[1] - a[0], b[1] - b[0])
        return inter / union if union > 0 else 0

    @classmethod
    def _match_intervals(
        cls,
        voice_intervals: list[tuple[float, float]],
        final_intervals: list[tuple[float, float]],
    ) -> list[int]:
        """对每条粗转返回最佳精转下标（-1 表示未匹配）。

        与原全量扫描语义一致：按粗转处理顺序贪心、每条精转段只用一次、
        仅接受 IoU > 0.3，相同 IoU 取原列表中更靠前的段。
        """
        if not final_intervals:
            return [-1] * len(voice_intervals)
        index = _IntervalIndex(final_intervals)
        used = [False] * len(final_intervals)
        result: list[int] = []
        for v_start, v_end in voice_intervals:
            best_idx = -1
            best_iou = _IOU_MIN
            for candidate in index.overlapping(v_start, v_end):
                if used[candidate]:
                    continue
                fs, fe = final_intervals[candidate]
                iou = cls.iou((v_start, v_end), (fs, fe))
                if iou > best_iou or (iou == best_iou and best_idx >= 0 and candidate < best_idx):
                    best_iou = iou
                    best_idx = candidate
            if best_idx >= 0:
                used[best_idx] = True
            result.append(best_idx)
        return result

    @classmethod
    def merge(cls, jsonl_path: str, monitor_id: str,
              final_segments: list[TranscriptSegment],
              stream_start_wall: float,
              engine_name: str = "local_whisper_final",
              source_paths: Optional[list[Path]] = None) -> dict:
        """合并精转结果到粗转 JSONL

        返回 {matched: int, appended: int, filtered: int}
        """
        import time
        # 与 pipeline 粗转记录的口径保持一致（time.localtime），
        # 避免 UTC 与本地时间混用导致合并后按 timestamp 排序错乱
        now = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time()))
        # 与普通新增记录的时间游标分离：精转会原地改写粗转记录，
        # 需要独立版本字段供实时 UI 增量拉取并替换原文。
        updated_at = datetime.datetime.now().astimezone().isoformat(timespec="microseconds")
        
        jsonl_path = Path(jsonl_path)
        if not jsonl_path.exists():
            logger.warning(f"[ASR] JSONL 不存在: {jsonl_path}")
            return {"matched": 0, "appended": 0, "filtered": 0}

        # 读取所有记录
        all_records: list[dict] = []
        compacted_segments = set()
        paths = source_paths or [jsonl_path]
        for source_path in paths:
            if source_path != jsonl_path:
                compacted_segments.add(source_path.name)
            with source_path.open("r", encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        try:
                            record = json.loads(line)
                        except ValueError:
                            # 崩溃可能留下截断的末行；跳过该行，不让整场精转合并失败。
                            logger.warning(f"[ASR] 跳过无法解析的日志行: {source_path.name}")
                            continue
                        if not isinstance(record, dict):
                            continue
                        compacted_segments.update(record.pop("_compacted_segments", []))
                        all_records.append(record)
        # A previous interrupted compaction may leave archived copies behind.
        unique_records = {}
        for index, record in enumerate(all_records):
            unique_records[record.get("entry_id") or ("row", index)] = record
        all_records = list(unique_records.values())

        # 分离语音粗转记录与其他记录
        voice_records = []
        other_records = []
        for rec in all_records:
            if rec.get("message_action") == "语音":
                voice_records.append(rec)
            else:
                other_records.append(rec)

        # 构建精转段的时间区间
        final_intervals = [(s.start, s.end, s.text, s.confidence) for s in final_segments if s.text.strip()]

        # 精转没有产出任何有效句段（引擎失败 / 整段静音 / 全部空文本）：
        # 这表示"没有精转结果"，而不是"所有粗转都是噪音"。此时保留粗转原文、
        # 不改写文件，避免整场文稿被原地覆盖成 "[噪音/静音已过滤]" 且不可恢复。
        if not final_intervals:
            preserved = sum(1 for r in voice_records if r.get("draft_flag", True) is not False)
            logger.warning(
                f"[ASR] 精转未产出有效句段，保留 {preserved} 条粗转原文，跳过噪音标记 "
                f"(monitor: {monitor_id}, file: {jsonl_path.name})"
            )
            return {"matched": 0, "appended": 0, "filtered": 0}

        # 贪心匹配：粗转记录按 start_offset 排序，精转段也排序
        voice_records.sort(key=lambda r: r.get("start_offset", 0))
        matched = 0
        voice_intervals = [
            (r.get("start_offset", 0), r.get("start_offset", 0) + r.get("duration", 2))
            for r in voice_records
        ]
        matches = cls._match_intervals(
            voice_intervals,
            [(fs, fe) for fs, fe, _, _ in final_intervals],
        )
        used_final = [False] * len(final_intervals)
        for best_idx in matches:
            if best_idx >= 0:
                used_final[best_idx] = True

        for vrec, best_idx in zip(voice_records, matches):
            if best_idx >= 0:
                _, _, ft, fc = final_intervals[best_idx]
                vrec["message_content"] = ft
                vrec["confidence"] = fc
                vrec["draft_flag"] = False
                vrec["engine"] = engine_name
                vrec["updated_at"] = updated_at
                matched += 1

        # 未匹配的精转段追加为新记录
        appended = 0
        for fi, (fs, fe, ft, fc) in enumerate(final_intervals):
            if not used_final[fi]:
                new_rec = {
                    "timestamp": now,
                    "entry_id": __import__("uuid").uuid4().hex,
                    "monitor_id": monitor_id,
                    "message_action": "语音",
                    "message_content": ft,
                    "start_offset": fs,
                    "duration": fe - fs,
                    "confidence": fc,
                    "draft_flag": False,
                    "engine": engine_name,
                    "updated_at": updated_at,
                }
                voice_records.append(new_rec)
                appended += 1

        # 未匹配的粗转记录标记为噪音（仅在存在至少一段有效精转时执行，见上方守卫）
        filtered = 0
        for vrec in voice_records:
            if vrec.get("draft_flag", True) is not False:
                vrec["message_content"] = "[噪音/静音已过滤]"
                vrec["draft_flag"] = False
                vrec["updated_at"] = updated_at
                filtered += 1

        # 合并排序：所有记录按 timestamp 排序
        all_merged = voice_records + other_records
        all_merged.sort(key=lambda r: r.get("timestamp", ""))
        if all_merged and compacted_segments:
            # Commit the consumed archive list with the replacement itself.
            # Readers can ignore stale archives even if cleanup is interrupted.
            all_merged[0]["_compacted_segments"] = sorted(compacted_segments)

        # 原子重写（Windows 下句柄占用会抛 PermissionError，重试一次兜底）。
        # 临时名必须唯一：固定 .jsonl.tmp 会让并发/重入的合并互相覆盖。
        fd, tmp_name = tempfile.mkstemp(
            dir=str(jsonl_path.parent), prefix=f".{jsonl_path.name}.", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                for rec in all_merged:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            try:
                tmp_path.replace(jsonl_path)
            except PermissionError:
                time.sleep(0.5)
                tmp_path.replace(jsonl_path)
        finally:
            tmp_path.unlink(missing_ok=True)

        logger.info(f"[ASR] 精转合并完成: matched={matched}, appended={appended}, filtered={filtered}")
        return {"matched": matched, "appended": appended, "filtered": filtered}
