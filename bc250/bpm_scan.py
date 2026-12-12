#!/usr/bin/env python3
"""곡별 BPM 추정 (numpy + ffmpeg 만 사용).

librosa 없이 에너지 온셋 간격의 중앙값으로 BPM 을 구한다.
- ffmpeg 로 30~90초 구간을 16kHz mono s16le 로 디코드
- 40ms 윈도우 RMS → 적응 문턱(직전 평균 x 1.45) 돌파를 온셋으로 기록
- 온셋 간격(0.25~1.6s)의 중앙값 → BPM, 60~180 밖이면 2배/0.5배 보정

출력: JSON { "id": {"bpm": 118, "conf": 0.8, "gaps": 42}, ... }
사용: python3 bpm_scan.py [--limit N] [--start ID] [--out PATH]
"""

import argparse
import json
import math
import os
import sqlite3
import subprocess
import sys
import wave

import numpy as np

DB = os.path.expanduser("~/.hermes/scripts/music.db")
MUSIC_DIR = os.path.expanduser("~/음악")
SR = 16000
WIN = 640          # 40ms @16k
ANALYZE_SEC = 75   # 앞 75초만(보통 인트로+1절)


def decode(path: str, seconds: int = ANALYZE_SEC) -> np.ndarray | None:
    cmd = [
        "ffmpeg", "-v", "error", "-nostdin", "-t", str(seconds),
        "-i", path, "-ac", "1", "-ar", str(SR), "-f", "s16le", "pipe:1",
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=120)
    except Exception:
        return None
    if out.returncode != 0 or not out.stdout:
        return None
    return np.frombuffer(out.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def onset_gaps(sig: np.ndarray) -> list:
    n = len(sig) // WIN
    if n < 40:
        return []
    frames = sig[: n * WIN].reshape(n, WIN)
    rms = np.sqrt((frames ** 2).mean(axis=1) + 1e-12)

    gaps = []
    prev_mean = float(np.median(rms[:10]))
    last = -1.0
    t = 0.0
    step = WIN / SR
    for i, e in enumerate(rms):
        t = i * step
        # 적응 문턱: 직전 평균의 1.45배 + 최소 증가분
        if e > prev_mean * 1.45 and e - prev_mean > 1e-3:
            if last < 0 or (t - last) > 0.22:
                if last >= 0:
                    gaps.append(t - last)
                last = t
        prev_mean = 0.92 * prev_mean + 0.08 * float(e)
    return gaps


def bpm_from_gaps(gaps: list) -> tuple:
    if len(gaps) < 6:
        return 0.0, 0.0
    g = np.array([x for x in gaps if 0.22 <= x <= 2.0], dtype=np.float32)
    if len(g) < 6:
        return 0.0, 0.0
    med = float(np.median(g))
    bpm = 60.0 / med
    # 옥타브 오류 보정: 60~180 밖이면 배수 조정
    while bpm < 60:
        bpm *= 2
    while bpm > 180:
        bpm /= 2
    # 신뢰도: 중앙값 근처(±25%) 비율
    near = np.abs(g - med) / med
    conf = float((near < 0.25).mean())
    return round(bpm, 1), round(conf, 3)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--out", default=os.path.expanduser("~/AI/Ai_Programs/bpm_scan.json"))
    a = ap.parse_args()

    con = sqlite3.connect(DB, timeout=20)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT id, path, title, artist, energy FROM tracks WHERE id >= ? ORDER BY id",
        (a.start,),
    ).fetchall()
    con.close()
    if a.limit:
        rows = rows[: a.limit]

    total = len(rows)
    res = {}
    if os.path.exists(a.out):
        try:
            res = json.load(open(a.out, encoding="utf-8"))
        except Exception:
            res = {}

    ok = fail = 0
    for idx, r in enumerate(rows, 1):
        tid = str(r["id"])
        if tid in res and res[tid].get("bpm"):
            ok += 1
            continue
        path = r["path"] if os.path.isabs(r["path"]) else os.path.join(MUSIC_DIR, r["path"])
        if not os.path.exists(path):
            res[tid] = {"bpm": 0, "conf": 0, "err": "missing"}
            fail += 1
            continue
        sig = decode(path)
        if sig is None:
            res[tid] = {"bpm": 0, "conf": 0, "err": "decode"}
            fail += 1
        else:
            bpm, conf = bpm_from_gaps(onset_gaps(sig))
            res[tid] = {"bpm": bpm, "conf": conf}
            if bpm:
                ok += 1
            else:
                fail += 1
        if idx % 10 == 0 or idx == total:
            json.dump(res, open(a.out, "w", encoding="utf-8"), ensure_ascii=False)
            print(f"[{idx}/{total}] ok={ok} fail={fail} last={r['title']!r} bpm={res[tid].get('bpm')}", flush=True)

    json.dump(res, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    vals = [v["bpm"] for v in res.values() if v.get("bpm")]
    if vals:
        arr = np.array(vals)
        print("DONE", len(res), "bpm median", float(np.median(arr)),
              "p10", float(np.percentile(arr, 10)), "p90", float(np.percentile(arr, 90)))
    else:
        print("DONE no bpm")


if __name__ == "__main__":
    main()
