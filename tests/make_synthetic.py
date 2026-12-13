#!/usr/bin/env python3
"""既知BPMの合成曲を作る (キック+ハット+ベース)。開始オフセット付き。"""
import math
import struct
import sys
import wave
from pathlib import Path

SR = 44100


def make(path: Path, bpm: float, offset: float, seconds: float = 90.0, seed_note=0):
    n = int(SR * seconds)
    samples = [0.0] * n
    beat = 60.0 / bpm
    t = offset
    k = 0
    while t < seconds - 0.2:
        # キック: 減衰サイン 120->45Hz
        start = int(t * SR)
        for i in range(int(0.18 * SR)):
            if start + i >= n:
                break
            tt = i / SR
            freq = 45 + 75 * math.exp(-tt * 30)
            samples[start + i] += 0.9 * math.sin(2 * math.pi * freq * tt) * math.exp(-tt * 18)
        # ベース: 拍ごとに音程が変わる短い矩形波風
        note = [55.0, 55.0, 65.41, 49.0][k % 4] * (2 ** (seed_note / 12))
        for i in range(int(beat * 0.9 * SR)):
            if start + i >= n:
                break
            tt = i / SR
            samples[start + i] += 0.25 * math.sin(2 * math.pi * note * tt) * min(tt * 50, 1)
        # ハット: 裏拍のノイズ風 (高周波サインの束)
        hat_start = int((t + beat / 2) * SR)
        for i in range(int(0.05 * SR)):
            if hat_start + i >= n:
                break
            tt = i / SR
            samples[hat_start + i] += 0.18 * math.sin(2 * math.pi * 8000 * tt) * math.exp(-tt * 120)
        t += beat
        k += 1
    peak = max(abs(s) for s in samples) or 1
    frames = b"".join(struct.pack("<hh", int(s / peak * 30000), int(s / peak * 30000))
                      for s in samples)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(frames)


if __name__ == "__main__":
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    specs = [  # (名前, BPM, 開始オフセット)
        ("song_114", 114.0, 0.0),
        ("song_129", 129.0, 1.3),
        ("song_131", 131.0, 0.4),
        ("song_139", 139.0, 2.1),
        ("song_144", 144.0, 0.0),
        ("song_149", 149.0, 0.7),
        ("song_154", 154.0, 0.0),
        ("song_159", 159.0, 1.0),
        ("song_70", 70.0, 0.0),     # 倍テンポで140枠候補
        ("song_174", 174.0, 0.2),
        ("song_121", 121.0, 0.5),
        ("song_96", 96.0, 0.0),     # どの枠にも遠い
    ]
    for i, (name, bpm, offset) in enumerate(specs):
        make(out / f"{name}.wav", bpm, offset, seed_note=i % 5)
        print(name, bpm, offset)
