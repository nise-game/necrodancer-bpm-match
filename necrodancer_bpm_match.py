#!/usr/bin/env python3
"""ローカル音楽フォルダから Crypt of the NecroDancer 用リソースパックを作る。

フォルダ内の音源を走査して BPM と最初のビート位置を推定し、各フロアの
バニラ BPM に最も近い曲を全体最適で割り当てる。割り当てた曲は
バニラ BPM・バニラ尺へタイムストレッチして Virt サントラ差し替え用の
リソースパック (music/*_3.ogg) として出力する。beatmap は差し替えないので
難易度と曲の長さはバニラ通りになる。

使い方:
  ./necrodancer_bpm_match.py ~/Music
  ./necrodancer_bpm_match.py ~/Music --report-only
  ./necrodancer_bpm_match.py ~/Music --seed 2 --out ~/bpm-match-2
  ./necrodancer_bpm_match.py ~/Music --install-to ~/.steam/steam/steamapps/common/"Crypt of the NecroDancer"/mods

依存: ffmpeg / ffprobe (rubberband フィルタ入り)。numpy があれば高速化に使う。
解析結果は出力先の .bpm-cache.json にキャッシュされる。
推定が外れた曲は overrides.json で直せる:
  {"相対パス.mp3": {"bpm": 128.0, "start_sec": 3.75}, "除外したい曲.mp3": {"exclude": true}}
"""
import argparse
import hashlib
import json
import math
import random
import shutil
import subprocess
import sys
import tempfile
from array import array
from pathlib import Path

try:
    import numpy as np
except ImportError:  # numpy 無しでも動く (遅い)
    np = None

AUDIO_EXTS = {".mp3", ".ogg", ".flac", ".m4a", ".aac", ".opus", ".wav", ".webm", ".wma"}
SR = 22050
HOP = 256
WIN = 1024
FPS = SR / HOP
ANALYZE_MAX_SEC = 360.0

# バニラ枠: (枠名, 目標BPM, バニラ尺[秒], ループするか, 出力ファイル名)
# 尺は現行版 data/music の Virt(_3) 音源から実測した値。
SLOTS = [
    ("lobby", 130, 66.46, True, ["lobby_3.ogg"]),
    ("1-1", 115, 183.65, False, ["zone1_1_3.ogg"]),
    ("1-2", 130, 167.08, False, ["zone1_2_3.ogg"]),
    ("1-3", 140, 178.29, False, ["zone1_3_3.ogg"]),
    ("2-1", 130, 158.77, False, ["zone2_1_3.ogg"]),
    ("2-2", 140, 174.86, False, ["zone2_2_3.ogg"]),
    ("2-3", 150, 172.80, False, ["zone2_3_3.ogg"]),
    ("3-1", 135, 168.89, False, ["zone3_1_3c.ogg", "zone3_1_3h.ogg"]),
    ("3-2", 145, 172.14, False, ["zone3_2_3c.ogg", "zone3_2_3h.ogg"]),
    ("3-3", 155, 179.61, False, ["zone3_3_3c.ogg", "zone3_3_3h.ogg"]),
    ("4-1", 130, 182.23, False, ["zone4_1_3.ogg"]),
    ("4-2", 145, 163.38, False, ["zone4_2_3.ogg"]),
    ("4-3", 160, 163.50, False, ["zone4_3_3.ogg"]),
    ("5-1", 130, 184.54, False, ["zone5_1_3.ogg"]),
    ("5-2", 140, 154.21, False, ["zone5_2_3.ogg"]),
    ("5-3", 155, 185.73, False, ["zone5_3_3.ogg"]),
    ("KC", 120, 47.99, True, ["boss_1_3.ogg"]),    # King Conga
    ("DM", 175, 60.34, True, ["boss_2_3.ogg"]),    # Death Metal
    ("DB", 123, 39.02, True, ["boss_3_3.ogg"]),    # Deep Blues
    ("CR", 126, 53.33, True, ["boss_4_3.ogg"]),    # Coral Riff
    ("FM", 150, 115.20, True, ["boss_9_3.ogg"]),   # Fortissimole
]
BOSS_SLOTS = {"KC", "DM", "DB", "CR", "FM"}


# ---------------------------------------------------------------- 音源解析

def probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:format_tags",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True).stdout
    fmt = json.loads(out).get("format", {})
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    tag_bpm = None
    for key in ("bpm", "tbpm", "tempo"):
        if key in tags:
            try:
                v = float(str(tags[key]).strip())
                if 40 <= v <= 300:
                    tag_bpm = v
            except ValueError:
                pass
            break
    return {
        "duration": float(fmt.get("duration") or 0),
        "title": tags.get("title") or path.stem,
        "artist": tags.get("artist") or "",
        "tag_bpm": tag_bpm,
    }


def decode_pcm(path: Path) -> bytes:
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-t", str(ANALYZE_MAX_SEC),
         "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
        capture_output=True, check=True).stdout


def onset_envelope(pcm: bytes):
    """(全帯域, 低域) のオンセット強度。低域はビート位相の判定に使う
    (裏拍のハットに引っ張られないため)。"""
    if np is not None:
        x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        if len(x) < WIN + HOP:
            return [], []
        n_frames = 1 + (len(x) - WIN) // HOP
        idx = np.arange(WIN)[None, :] + HOP * np.arange(n_frames)[:, None]
        frames = x[idx] * np.hanning(WIN).astype(np.float32)
        mag = np.abs(np.fft.rfft(frames, axis=1))
        low_bins = max(int(200 * WIN / SR), 1)  # ~200Hz 以下

        def flux_of(m):
            flux = np.maximum(np.diff(m, axis=0), 0).sum(axis=1)
            env = np.concatenate([[0.0], flux])
            kernel = np.ones(43) / 43
            env = np.maximum(env - np.convolve(env, kernel, mode="same"), 0)
            peak = env.max()
            return (env / peak if peak > 0 else env).tolist()

        return flux_of(mag), flux_of(mag[:, :low_bins])

    samples = array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if len(samples) < WIN + HOP:
        return [], []
    energies = []
    for start in range(0, len(samples) - WIN, HOP):
        total = 0
        for i in range(start, start + WIN, 4):
            v = samples[i]
            total += v * v
        energies.append(math.sqrt(total))
    env = [0.0] + [max(energies[i] - energies[i - 1], 0.0)
                   for i in range(1, len(energies))]
    peak = max(env) if env else 0
    if peak > 0:
        env = [v / peak for v in env]
    return env, env


def _autocorr(env: list) -> list:
    n = len(env)
    mean = sum(env) / n
    centered = [v - mean for v in env]
    max_lag = int(60 * FPS / 45) + 2
    ac = []
    for lag in range(max_lag + 1):
        s = 0.0
        for i in range(n - lag):
            s += centered[i] * centered[i + lag]
        ac.append(s / max(n - lag, 1))
    return ac


def _interp(ac: list, lag: float) -> float:
    if lag < 0 or lag >= len(ac) - 1:
        return 0.0
    lo = int(lag)
    frac = lag - lo
    return ac[lo] * (1 - frac) + ac[lo + 1] * frac


def estimate_tempo(env: list):
    """(bpm, confidence) を返す。confidence は自己相関ピーク比 0..1 程度。"""
    if len(env) < FPS * 8:
        return None, 0.0
    ac = _autocorr(env)
    if ac[0] <= 0:
        return None, 0.0
    best_bpm, best_score = None, -1e18
    bpm = 50.0
    scores = []
    while bpm <= 230.0:
        lag = 60 * FPS / bpm
        # 周期の整数倍も加算して安定させる (倍テンポ側が勝ちすぎないよう減衰)
        score = (_interp(ac, lag) + 0.5 * _interp(ac, lag * 2)
                 + 0.25 * _interp(ac, lag * 3))
        prior = math.exp(-0.5 * (math.log2(bpm / 132.0) / 0.6) ** 2)
        score *= 0.35 + 0.65 * prior
        scores.append((bpm, score))
        if score > best_score:
            best_bpm, best_score = bpm, score
        bpm += 0.25
    # 放物線補間で微調整
    i = max(range(len(scores)), key=lambda j: scores[j][1])
    if 0 < i < len(scores) - 1:
        y0, y1, y2 = scores[i - 1][1], scores[i][1], scores[i + 1][1]
        denom = y0 - 2 * y1 + y2
        if denom != 0:
            shift = 0.5 * (y0 - y2) / denom
            if abs(shift) <= 1:
                best_bpm += shift * 0.25
    confidence = max(0.0, min(1.0, _interp(ac, 60 * FPS / best_bpm) / ac[0] * 2.2))
    return best_bpm, confidence


def _fold(env: list, period: float):
    """周期で折り畳んだ平均プロファイルと、その鋭さ (ピーク-平均) を返す。"""
    bins = max(int(round(period)), 1)
    folded = [0.0] * bins
    counts = [0] * bins
    for i, v in enumerate(env):
        b = int(i % period) % bins
        folded[b] += v
        counts[b] += 1
    folded = [folded[b] / max(counts[b], 1) for b in range(bins)]
    smoothed = [(folded[b - 1] + 2 * folded[b] + folded[(b + 1) % bins]) / 4
                for b in range(bins)]
    # 裏拍 (半周期先) との差で評価し、ハット側の位相を選ばないようにする
    phase = max(range(bins),
                key=lambda b: smoothed[b] - 0.5 * smoothed[(b + bins // 2) % bins])
    sharpness = smoothed[phase] - sum(smoothed) / bins
    return phase, sharpness


def refine_tempo_phase(env: list, bpm0: float):
    """折り畳みの鋭さで BPM を微調整し、ビート位相 [秒] も同時に得る。

    自己相関だけだと BPM が 0.5% 程度ずれ、曲全体で位相が流れてしまう。
    最初の強い部分から60秒を折り畳んで最も鋭くなる周期を探す。
    """
    if not env or not bpm0:
        return bpm0, 0.0
    first_strong = next((i for i, v in enumerate(env) if v > 0.5), 0)
    seg_start = max(first_strong - int(2 * FPS), 0)
    segment = env[seg_start:seg_start + int(60 * FPS)]
    if len(segment) < FPS * 8:
        segment = env[:int(60 * FPS)]
        seg_start = 0
    best = None
    factor = -0.02
    while factor <= 0.0201:
        bpm = bpm0 * (1 + factor)
        phase, sharpness = _fold(segment, 60 * FPS / bpm)
        if best is None or sharpness > best[2]:
            best = (bpm, phase, sharpness)
        factor += 0.0005
    bpm, phase, _sharp = best
    # フラックスのピークは実ビートより約2.5フレーム早く立つので補正する。
    # 位相はセグメント開始位置を基準に曲頭へ戻す。
    period_sec = 60 / bpm
    phase_sec = (seg_start + phase) / FPS + 2.5 / FPS
    phase_sec %= period_sec
    return bpm, phase_sec


def estimate_start(env: list, bpm: float, duration: float,
                   phase_sec: float = 0.0) -> float:
    """ビート位相から、頭合わせに使う最初のビート時刻 [秒] を推定する。"""
    if not env or not bpm:
        return 0.0

    def beat_strength(k: int) -> float:
        center = int(round((phase_sec + k * 60 / bpm) * FPS))
        lo, hi = max(center - 1, 0), min(center + 2, len(env))
        return max(env[lo:hi]) if lo < hi else 0.0

    strengths = [beat_strength(k) for k in range(64)]
    strong = sorted(strengths, reverse=True)[:16]
    threshold = 0.35 * (sum(strong) / len(strong)) if strong else 0
    for k in range(17):
        t = phase_sec + k * 60 / bpm
        if t > min(duration - 15, 12.0):
            break
        if strengths[k] >= threshold:
            return max(t, 0.0)
    return max(phase_sec, 0.0)


def analyze(path: Path, rel: str, cache: dict, overrides: dict,
            use_tag_bpm: bool) -> dict:
    stat = path.stat()
    key = hashlib.sha1(f"v3|{path.resolve()}|{stat.st_size}|{int(stat.st_mtime)}"
                       .encode()).hexdigest()
    if key in cache:
        info = dict(cache[key])
    else:
        info = probe(path)
        env, env_low = onset_envelope(decode_pcm(path))
        bpm, confidence = estimate_tempo(env)
        if bpm:
            bpm, phase_sec = refine_tempo_phase(env_low, bpm)
            start_sec = estimate_start(env_low, bpm, info["duration"], phase_sec)
        else:
            start_sec = 0.0
        info.update({"bpm": bpm, "confidence": round(confidence, 3),
                     "start_sec": round(start_sec, 3)})
        cache[key] = info
    info = dict(info)
    info["path"] = str(path)
    info["rel"] = rel
    if use_tag_bpm and info.get("tag_bpm"):
        info["bpm"] = info["tag_bpm"]
        info["confidence"] = max(info.get("confidence", 0), 0.9)
    ov = overrides.get(rel) or overrides.get(path.name) or {}
    if ov.get("exclude"):
        info["excluded"] = True
    if "bpm" in ov:
        info["bpm"] = float(ov["bpm"])
        info["confidence"] = 1.0
    if "start_sec" in ov:
        info["start_sec"] = float(ov["start_sec"])
    return info


# ---------------------------------------------------------------- 割り当て

def effective_bpms(bpm: float):
    """(実効BPM, オクターブ換算か) の候補。半分/倍テンポでも遊べる。"""
    yield bpm, False
    if bpm * 2 <= 260:
        yield bpm * 2, True
    if bpm / 2 >= 45:
        yield bpm / 2, True


def edge_cost(slot, song, max_deviation: float, rng: random.Random):
    name, target, _dur, loop, _files = slot
    if not song.get("bpm") or song.get("excluded"):
        return None
    duration = song["duration"]
    if loop:
        if duration < 20:
            return None
    elif duration < 40:
        return None
    best = None
    for eff, octave in effective_bpms(song["bpm"]):
        deviation = abs(eff - target) / target
        if deviation > max_deviation:
            continue
        cost = abs(math.log2(eff / target)) * 10
        if octave:
            cost += 0.15
        if not loop and duration < 120:
            cost += (120 - duration) / 120 * 0.3
        cost += (1 - min(song.get("confidence", 0), 1)) * 0.2
        cost += rng.random() * 0.02  # seed で近接候補の顔ぶれを変える
        if best is None or cost < best[0]:
            best = (cost, eff, deviation)
    return best


def assign(slots, songs, max_deviation: float, seed: int, allow_reuse: bool):
    """最小費用流で全体最適に割り当てる。枠 -> (曲index, 実効BPM, 偏差) or None。"""
    rng = random.Random(seed)
    costs = {}
    for si, slot in enumerate(slots):
        for gi, song in enumerate(songs):
            c = edge_cost(slot, song, max_deviation, rng)
            if c:
                costs[(si, gi)] = c
    if allow_reuse:
        result = {}
        for si, slot in enumerate(slots):
            cands = [(costs[(si, gi)][0], gi) for gi in range(len(songs))
                     if (si, gi) in costs]
            if cands:
                _cost, gi = min(cands)
                result[slot[0]] = (gi, costs[(si, gi)][1], costs[(si, gi)][2])
            else:
                result[slot[0]] = None
        return result

    # ノード: 0=source, 1..S=枠, S+1..S+G=曲, S+G+1=sink
    S, G = len(slots), len(songs)
    SRC, SNK = 0, S + G + 1
    graph = [[] for _ in range(SNK + 1)]  # (to, cap, cost, rev_index)

    def add_edge(u, v, cap, cost):
        graph[u].append([v, cap, cost, len(graph[v])])
        graph[v].append([u, 0, -cost, len(graph[u]) - 1])

    skip_cost = int((abs(math.log2(1 + max_deviation)) * 10 + 0.35) * 10000)
    for si in range(S):
        add_edge(SRC, 1 + si, 1, 0)
        add_edge(1 + si, SNK, 1, skip_cost)  # 空き枠 (バニラのまま)
    for gi in range(G):
        add_edge(1 + S + gi, SNK, 1, 0)
    for (si, gi), (cost, _eff, _dev) in costs.items():
        add_edge(1 + si, 1 + S + gi, 1, int(cost * 10000))

    # 逐次最短路 (Bellman-Ford、規模が小さいので十分)
    for _ in range(S):
        dist = [math.inf] * (SNK + 1)
        prev = [None] * (SNK + 1)
        dist[SRC] = 0
        for _ in range(SNK + 1):
            updated = False
            for u in range(SNK + 1):
                if dist[u] == math.inf:
                    continue
                for ei, e in enumerate(graph[u]):
                    if e[1] > 0 and dist[u] + e[2] < dist[e[0]]:
                        dist[e[0]] = dist[u] + e[2]
                        prev[e[0]] = (u, ei)
                        updated = True
            if not updated:
                break
        if prev[SNK] is None:
            break
        v = SNK
        while v != SRC:
            u, ei = prev[v]
            graph[u][ei][1] -= 1
            graph[v][graph[u][ei][3]][1] += 1
            v = u

    result = {}
    for si, slot in enumerate(slots):
        chosen = None
        for e in graph[1 + si]:
            if 1 + S <= e[0] < 1 + S + G and e[1] == 0:  # 使用済み辺
                gi = e[0] - 1 - S
                if (si, gi) in costs:
                    chosen = (gi, costs[(si, gi)][1], costs[(si, gi)][2])
        result[slot[0]] = chosen
    return result


# ---------------------------------------------------------------- パック生成

def peak_db(path: Path) -> float:
    r = subprocess.run(["ffmpeg", "-i", str(path), "-af", "volumedetect",
                        "-f", "null", "-"], capture_output=True, text=True)
    for line in r.stderr.splitlines():
        if "max_volume" in line:
            return float(line.split(":")[1].strip().split()[0])
    return 0.0


def build_track(slot, song, eff_bpm: float, music_dir: Path, normalize: bool):
    _name, target, dur, loop, files = slot
    tempo = target / eff_bpm
    start = float(song.get("start_sec") or 0)
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "out.wav"
        ogg = Path(td) / "out.ogg"
        filters = [f"rubberband=tempo={tempo:.6f}", f"atrim=0:{dur}",
                   "asetpts=N/SR/TB", "aresample=async=1:first_pts=0"]
        if not loop:
            filters.append(f"afade=t=out:st={max(dur - 0.05, 0)}:d=0.05")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-stream_loop", "-1",
             "-ss", str(start), "-i", song["path"],
             "-af", ",".join(filters), "-t", str(dur),
             "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le", str(wav)],
            check=True)
        enc = ["ffmpeg", "-y", "-v", "error", "-i", str(wav)]
        if normalize:
            gain = -1.0 - peak_db(wav)
            if abs(gain) > 0.1:
                enc += ["-af", f"volume={gain:.2f}dB"]
        enc += ["-c:a", "libvorbis", "-q:a", "6", str(ogg)]
        subprocess.run(enc, check=True)
        music_dir.mkdir(parents=True, exist_ok=True)
        data = ogg.read_bytes()
        for name in files:
            (music_dir / name).write_bytes(data)


def write_report(out_dir: Path, slots, songs, result, source_dir: Path):
    rows = []
    lines = ["# BPMマッチ割り当て", "",
             f"走査元: `{source_dir}` / 候補 {len(songs)} 曲", "",
             "| 枠 | 目標BPM | 曲 | 推定BPM | 実効BPM | 偏差 | 開始位置 | 長さ | 信頼度 |",
             "|---|---:|---|---:|---:|---:|---:|---:|---:|"]
    for slot in slots:
        name, target = slot[0], slot[1]
        chosen = result.get(name)
        if not chosen:
            lines.append(f"| {name} | {target} | (空き: バニラのまま) | | | | | | |")
            rows.append({"slot": name, "target_bpm": target, "song": None})
            continue
        gi, eff, deviation = chosen
        song = songs[gi]
        label = song["title"] + (f" / {song['artist']}" if song["artist"] else "")
        lines.append(
            f"| {name} | {target} | {label} | {song['bpm']:.1f} | {eff:.1f} "
            f"| {deviation * 100:.1f}% | {song['start_sec']:.2f}s "
            f"| {song['duration']:.0f}s | {song['confidence']:.2f} |")
        rows.append({"slot": name, "target_bpm": target, "song": song["rel"],
                     "title": song["title"], "artist": song["artist"],
                     "bpm": song["bpm"], "effective_bpm": eff,
                     "deviation": deviation, "start_sec": song["start_sec"],
                     "duration": song["duration"],
                     "confidence": song["confidence"]})
    (out_dir / "assignment.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out_dir / "assignment.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    return "\n".join(lines)


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("source", help="音楽フォルダ")
    ap.add_argument("--out", default="bpm-match", help="リソースパック出力先 (既定: ./bpm-match)")
    ap.add_argument("--report-only", action="store_true", help="割り当て表だけ作る")
    ap.add_argument("--max-deviation", type=float, default=0.12,
                    help="許容するBPM偏差の上限 (既定: 0.12 = 12%%)")
    ap.add_argument("--seed", type=int, default=0, help="近接候補の顔ぶれを変える種")
    ap.add_argument("--zones-only", action="store_true", help="ロビーとボスを除く")
    ap.add_argument("--allow-reuse", action="store_true", help="同じ曲の複数枠使用を許す")
    ap.add_argument("--no-recursive", action="store_true", help="サブフォルダを走査しない")
    ap.add_argument("--ignore-tag-bpm", action="store_true", help="タグのBPMを使わない")
    ap.add_argument("--overrides", help="overrides.json のパス")
    ap.add_argument("--no-normalize", action="store_true", help="音量正規化をしない")
    ap.add_argument("--install-to", help="ゲームの mods フォルダへコピーする")
    ap.add_argument("--force", action="store_true", help="既存パックを上書きする")
    args = ap.parse_args()

    source_dir = Path(args.source).expanduser()
    if not source_dir.is_dir():
        sys.exit(f"フォルダが無い: {source_dir}")
    out_dir = Path(args.out).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    overrides = {}
    if args.overrides:
        overrides = json.loads(Path(args.overrides).expanduser()
                               .read_text(encoding="utf-8"))

    paths = sorted(p for p in (source_dir.rglob("*") if not args.no_recursive
                               else source_dir.iterdir())
                   if p.is_file() and p.suffix.lower() in AUDIO_EXTS
                   and not any(part.startswith(".") for part in p.parts))
    if not paths:
        sys.exit(f"音源が見つからない: {source_dir}")

    cache_path = out_dir / ".bpm-cache.json"
    cache = {}
    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            cache = {}

    songs, failed = [], []
    for i, path in enumerate(paths, 1):
        rel = str(path.relative_to(source_dir))
        try:
            info = analyze(path, rel, cache, overrides, not args.ignore_tag_bpm)
        except (subprocess.CalledProcessError, OSError, ValueError) as e:
            failed.append((rel, str(e)))
            continue
        songs.append(info)
        bpm = f"{info['bpm']:.1f}" if info.get("bpm") else "?"
        print(f"[{i}/{len(paths)}] {rel}  BPM {bpm}  "
              f"開始 {info['start_sec']:.2f}s  信頼度 {info['confidence']:.2f}")
    cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    for rel, err in failed:
        print(f"解析失敗: {rel} ({err})", file=sys.stderr)

    slots = [s for s in SLOTS
             if not (args.zones_only and (s[0] == "lobby" or s[0] in BOSS_SLOTS))]
    result = assign(slots, songs, args.max_deviation, args.seed, args.allow_reuse)
    report = write_report(out_dir, slots, songs, result, source_dir)
    print("\n" + report)

    filled = sum(1 for v in result.values() if v)
    if args.report_only:
        print(f"\n割り当て {filled}/{len(slots)} 枠 (report-only)")
        return
    if not filled:
        sys.exit("割り当てできる曲が無い。--max-deviation を広げてみて。")

    music_dir = out_dir / "music"
    for slot in slots:
        chosen = result.get(slot[0])
        if not chosen:
            continue
        gi, eff, _dev = chosen
        build_track(slot, songs[gi], eff, music_dir, not args.no_normalize)
        print(f"生成: {slot[0]} <- {songs[gi]['rel']}")
    print(f"\n完了: {filled}/{len(slots)} 枠 -> {out_dir}")
    print("ゲームの mods/ にこのフォルダを置き、Customize > Resource Packs で"
          "有効化して、サウンドトラックを Virt に設定する。")

    if args.install_to:
        mods_dir = Path(args.install_to).expanduser()
        dest = mods_dir / out_dir.name
        if dest.exists() and not args.force:
            sys.exit(f"既にある: {dest} (上書きするなら --force)")
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(out_dir, dest,
                        ignore=shutil.ignore_patterns(".bpm-cache.json"))
        print(f"インストール: {dest}")


if __name__ == "__main__":
    main()
