# coding=utf-8
"""弹幕情绪评估集工具:抽样生成标注 CSV / 对已标注 CSV 评估 score_sentiment。

用法:
  python scripts/sentiment_eval.py sample --out datas/sentiment_eval.csv --n 200 --seed 42
  python scripts/sentiment_eval.py eval --csv datas/sentiment_eval.csv

CSV 格式: text,label —— label 由人工填写 pos/neu/neg 后,eval 子命令生效。
LLM 标注质量也可用同一份 CSV 对照抽检。
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import sys
from collections import Counter
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from utils.live_insights import extract_chat_text, score_sentiment

_LIVE_LOGS_DIR = _PROJECT_ROOT / "datas" / "live_logs"
_VALID_LABELS = ("pos", "neu", "neg")
_PRED_TO_SHORT = {"positive": "pos", "neutral": "neu", "negative": "neg"}


def _iter_chat_texts(logs_dir: Path):
    """遍历历史 JSONL 主文件,产出去重后的弹幕文本(不匹配归档段与 .tmp)。"""
    seen: set[str] = set()
    for path in sorted(logs_dir.glob("*.jsonl")):
        if not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8") as handle:
                for raw in handle:
                    try:
                        record = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if str(record.get("message_action") or "") != "消息":
                        continue
                    _, text = extract_chat_text(str(record.get("message_content") or ""))
                    text = " ".join(text.split())
                    if len(text) < 2 or text in seen:
                        continue
                    seen.add(text)
                    yield text
        except OSError:
            continue


def cmd_sample(args: argparse.Namespace) -> int:
    texts = list(_iter_chat_texts(_LIVE_LOGS_DIR))
    rng = random.Random(args.seed)
    rng.shuffle(texts)
    picked = texts[: args.n]
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["text", "label"])
        for text in picked:
            writer.writerow([text, ""])
    print(f"已抽样 {len(picked)} 条弹幕 -> {out}（请在 label 列人工填写 pos/neu/neg）")
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    rows: list[tuple[str, str]] = []
    with Path(args.csv).open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            label = (row.get("label") or "").strip().lower()
            text = (row.get("text") or "").strip()
            if text and label in _VALID_LABELS:
                rows.append((text, label))
    if not rows:
        print("CSV 中没有已标注行（label 需为 pos/neu/neg）")
        return 1

    correct = 0
    confusion: Counter[tuple[str, str]] = Counter()
    hits: Counter[str] = Counter()
    golds: Counter[str] = Counter()
    preds: Counter[str] = Counter()
    misses: list[tuple[str, str, str]] = []
    for text, gold in rows:
        pred_label, _, _ = score_sentiment(text)
        pred = _PRED_TO_SHORT[pred_label]
        golds[gold] += 1
        preds[pred] += 1
        confusion[(gold, pred)] += 1
        if pred == gold:
            correct += 1
            hits[gold] += 1
        else:
            misses.append((text, gold, pred))

    total = len(rows)
    print(f"已评估 {total} 条，准确率 {correct / total:.1%}（{correct}/{total}）")
    print("\n分类别 precision / recall:")
    for cls in _VALID_LABELS:
        p = hits[cls] / max(1, preds[cls])
        r = hits[cls] / max(1, golds[cls])
        print(f"  {cls:>4}: P={p:.1%} R={r:.1%}（gold={golds[cls]}, pred={preds[cls]}）")
    print("\n混淆（gold -> pred 不一致）:")
    for (gold, pred), cnt in sorted(confusion.items()):
        if gold != pred:
            print(f"  {gold} -> {pred}: {cnt}")
    print(f"\n误判样本（前 {args.show} 条）:")
    for text, gold, pred in misses[: args.show]:
        print(f"  [{gold}->{pred}] {text}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="弹幕情绪评估集工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sample = sub.add_parser("sample", help="从历史直播日志抽样生成待标注 CSV")
    p_sample.add_argument("--out", default="datas/sentiment_eval.csv")
    p_sample.add_argument("--n", type=int, default=200)
    p_sample.add_argument("--seed", type=int, default=42)

    p_eval = sub.add_parser("eval", help="对已标注 CSV 评估情绪规则准确率")
    p_eval.add_argument("--csv", default="datas/sentiment_eval.csv")
    p_eval.add_argument("--show", type=int, default=30, help="展示的误判样本条数")

    args = parser.parse_args()
    if args.cmd == "sample":
        return cmd_sample(args)
    return cmd_eval(args)


if __name__ == "__main__":
    raise SystemExit(main())
