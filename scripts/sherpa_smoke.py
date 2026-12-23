# coding: utf-8
"""sherpa-onnx 冒烟脚本：真实分片粗转(SenseVoice+VAD) + 流式(paraformer) + 整段精转计时。

用法: .venv/Scripts/python scripts/sherpa_smoke.py
"""
import sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services.asr.base import ChunkInfo
from services.asr.config import ASRConfig
from services.asr.providers.sherpa_onnx import SherpaOnnxEngine

AUDIO = ROOT / "datas/Downloads/live/541395769307_1bc31f92/audio"

cfg = ASRConfig()

# ── 1. SenseVoice 粗转（3 个真实分片） ──
engine = SherpaOnnxEngine(cfg, precision="rough")
for i in (1, 2, 3):
    wav = AUDIO / f"chunk_{i:04d}.wav"
    t0 = time.time()
    segs = engine.transcribe_chunk(ChunkInfo(index=i, path=str(wav),
                                             wall_clock_start=0, stream_elapsed_start=(i)*20.0, duration=20.0))
    dt = time.time() - t0
    print(f"\n[粗转 chunk_{i:04d}] 耗时 {dt:.1f}s (RTF≈{dt/20:.2f}), {len(segs)} 句")
    for s in segs:
        print(f"  [{s.start:6.2f}-{s.end:6.2f}] {s.text}")
engine.close()

# ── 2. streaming paraformer 流式粗转 ──
cfg2 = ASRConfig(); cfg2.sherpa_streaming = True
engine2 = SherpaOnnxEngine(cfg2, precision="rough")
t0 = time.time()
total = 0
for i in (1, 2, 3):
    wav = AUDIO / f"chunk_{i:04d}.wav"
    segs = engine2.transcribe_chunk(ChunkInfo(index=i, path=str(wav),
                                              wall_clock_start=0, stream_elapsed_start=(i)*20.0, duration=20.0))
    total += len(segs)
    for s in segs:
        print(f"  [流式 {s.start:5.2f}-{s.end:5.2f}] {s.text}")
print(f"\n[流式粗转] 3 片总耗时 {time.time()-t0:.1f}s, 共 {total} 句")
engine2.close()

# ── 3. SenseVoice 整段精转计时 ──
full = AUDIO / "full_audio.wav"
engine3 = SherpaOnnxEngine(cfg, precision="final")
t0 = time.time()
segs = list(engine3.transcribe_file(str(full)))
dt = time.time() - t0
import soundfile as sf
info = sf.info(str(full))
print(f"\n[精转 full_audio] 时长 {info.duration:.0f}s, 耗时 {dt:.1f}s (RTF≈{dt/info.duration:.3f}), {len(segs)} 句")
for s in segs[:8]:
    print(f"  [{s.start:7.2f}-{s.end:7.2f}] {s.text}")
print("  ...")
engine3.close()
print("\n冒烟完成")
