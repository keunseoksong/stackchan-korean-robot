#!/usr/bin/env python3
"""LVGL .bin 폰트 → 글자별 전진폭(px) JSON.

서버(play_music.py)가 이 표로 가사 줄바꿈 폭을 계산한다. 폰트를 다시 만들면
같이 다시 생성해야 한다(.bin 과 짝).
"""
import json
import struct
import sys


def main(bin_path, out_path):
    d = open(bin_path, "rb").read()
    base = struct.unpack_from("<I", d, 24)[0]
    lh = struct.unpack_from("<i", d, 12)[0]
    gb, gd, cm, _kern = struct.unpack_from("<IIII", d, base)
    A = base + cm
    gdsc = base + gd
    rs, rl, gs, ul, _gol, ll, t, _pad = struct.unpack_from("<IHHIIHBB", d, A)
    assert t == 3, f"sparse tiny cmap 기대, 실제 type={t}"
    lst = struct.unpack_from("<%dH" % ll, d, A + ul)

    adv = {}
    for i, rcp in enumerate(lst):
        _bi, advw, _bw, _bh, _ox, _oy = struct.unpack_from("<IIHHhh", d, gdsc + (gs + i) * 16)
        adv[rs + rcp] = round(advw / 16.0, 2)

    json.dump({"line_height": lh, "adv": adv}, open(out_path, "w"), ensure_ascii=False)
    print(f"{out_path}: {len(adv)}자, line_height={lh}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
