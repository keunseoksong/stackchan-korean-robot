#!/usr/bin/env python3
"""한글 포함 LVGL 폰트(.bin) 생성 — gfx_font_lv_load_from_binary 가 읽는 포맷.

구조(실측 확인, 이 프로젝트는 LV_FONT_FMT_TXT_LARGE=1):
  [0..12)  get_glyph_dsc/get_glyph_bitmap/release_glyph 포인터(0)
  [12)     line_height i32
  [16)     base_line   i32
  [20)     subpx/kerning/static_bitmap 비트, [21] underline_position, [22] thickness
  [24)     dsc 상대오프셋(=36), [28] fallback, [32] user_data
  dsc(24B) @36: glyph_bitmap(u32,rel), glyph_dsc(u32,rel), cmaps(u32,rel), kern_dsc(u32,rel),
                kern_scale(u16), bits(u16: cmap_num 9 | bpp 4 | kern_classes 1 | bitmap_format 2), stride(u8)
  cmap 1개(20B): range_start u32, range_length u16, glyph_id_start u16,
                 unicode_list u32(rel to cmaps), glyph_id_ofs_list u32, list_length u16, type u8, pad
  glyph_dsc 16B(LARGE): bitmap_index u32, adv_w u32(1/16px), box_w u16, box_h u16, ofs_x i16, ofs_y i16
  bitmap: 4bpp, 행 패딩 없음, 픽셀 인덱스 = (y*box_w+x), 짝수 x = 상위 니블

사용:
  ~/.hermes/hermes-agent/venv/bin/python make_font.py \
      --ttf /usr/share/fonts/google-noto-sans-cjk-fonts/NotoSansCJK-Regular.ttc --index 1 \
      --base <기존 폰트.bin> --out font_puhui_kr_20_4.bin --size 20
"""
import argparse
import json
import os
import struct
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from PIL import Image, ImageDraw, ImageFont

HANGUL = range(0xAC00, 0xD7A4)          # 11,172 음절 전체
ASCII = range(0x20, 0x7F)


def parse_codepoints(path):
    """기존 폰트(.bin)에서 코드포인트 목록을 뽑는다 (포맷 검증 겸용)."""
    d = open(path, "rb").read()
    base = struct.unpack_from("<I", d, 24)[0]
    gb, gd, cm, kern = struct.unpack_from("<IIII", d, base)
    ks, bits, stride = struct.unpack_from("<HHB", d, base + 16)
    A = base + cm
    cps = set()
    for i in range(bits & 0x1FF):
        rs, rl, gs, ul, gol, ll, t, pad = struct.unpack_from("<IHHIIHBB", d, A + i * 20)
        if t in (0, 2):
            cps.update(range(rs, rs + rl))
        else:
            cps.update(rs + x for x in struct.unpack_from("<%dH" % ll, d, A + ul))
    return cps, dict(line_height=struct.unpack_from("<i", d, 12)[0],
                     base_line=struct.unpack_from("<i", d, 16)[0], cmap_num=bits & 0x1FF,
                     bpp=(bits >> 9) & 0xF)


def render_glyphs(font, codepoints, ascent):
    glyphs = []
    skipped = []
    for cp in codepoints:
        ch = chr(cp)
        try:
            bbox = font.getbbox(ch)
            adv = font.getlength(ch)
        except Exception:
            skipped.append(cp)
            continue
        left, top, right, bottom = bbox
        bw, bh = right - left, bottom - top
        if bw < 0 or bh < 0:
            skipped.append(cp)
            continue
        glyphs.append(dict(cp=cp, adv=adv, left=left, top=top, bw=bw, bh=bh, ch=ch,
                           ofs_y=ascent - bottom))   # LVGL 규약: 기준선→하단(아래로 음수)
    return glyphs, skipped


def pack_bitmap(font, glyphs):
    out = bytearray()
    offsets = []
    for g in glyphs:
        offsets.append(len(out))
        bw, bh = g["bw"], g["bh"]
        if bw == 0 or bh == 0:
            continue
        img = Image.new("L", (bw, bh), 0)
        ImageDraw.Draw(img).text((-g["left"], -g["top"]), g["ch"], font=font, fill=255)
        px = img.load()
        acc = 0
        nib_cnt = 0
        for y in range(bh):
            for x in range(bw):
                v = (px[x, y] + 8) // 17
                if v > 15:
                    v = 15
                if nib_cnt % 2 == 0:
                    acc = v << 4
                else:
                    out.append(acc | v)
                nib_cnt += 1
        if nib_cnt % 2 == 1:          # 행 경계에서 홀수 픽셀이면 니블 마감
            out.append(acc)
    return bytes(out), offsets


def build(font, glyphs, offsets, bitmap, line_height, base_line, out_path):
    n = len(glyphs)
    lo = glyphs[0]["cp"]
    hi = glyphs[-1]["cp"]
    rng = hi - lo + 1
    assert rng <= 0xFFFF, f"range too wide: {rng}"

    cmaps_rel = 24                      # dsc(24B) 바로 뒤
    unicode_list = struct.pack("<%dH" % n, *[g["cp"] - lo for g in glyphs])
    unicode_list_rel = 20               # cmap 엔트리 1개(20B) 뒤
    glyph_dsc_rel = cmaps_rel + 20 + len(unicode_list)
    glyph_dsc_rel += (-glyph_dsc_rel) % 4
    bitmap_rel = glyph_dsc_rel + 16 * (n + 1)
    bitmap_rel += (-bitmap_rel) % 4

    blob = bytearray()
    blob += b"\x00" * 12                       # 함수 포인터
    blob += struct.pack("<ii", line_height, base_line)
    blob += struct.pack("<BBBB", 0, 0, 0, 0)   # subpx/kerning/static, underline_pos, thickness, pad
    blob += struct.pack("<III", 36, 0, 0)      # dsc 오프셋, fallback, user_data
    assert len(blob) == 36

    bits = (1 & 0x1FF) | (4 << 9) | (0 << 13) | (0 << 14)
    blob += struct.pack("<IIIIHHB", bitmap_rel, glyph_dsc_rel, cmaps_rel, 0, 0, bits, 0)
    blob += b"\x00" * (24 - 21)                # dsc 구조체 정렬 패딩
    assert len(blob) == 36 + 24, len(blob)

    blob += struct.pack("<IHHIIHBB", lo, rng, 1, unicode_list_rel, 0, n, 3, 0)
    blob += unicode_list
    pad = (36 + glyph_dsc_rel) - len(blob)
    assert 0 <= pad < 4, (pad, len(blob), glyph_dsc_rel)
    blob += b"\x00" * pad

    blob += struct.pack("<IIHHhh", 0, 0, 0, 0, 0, 0)   # 글리프 0 = 더미(기기는 0을 '없음'으로 봄)
    for g, off in zip(glyphs, offsets):
        blob += struct.pack("<IIHHhh", off, int(round(g["adv"] * 16)),
                            g["bw"], g["bh"], g["left"], g["ofs_y"])
    pad = (36 + bitmap_rel) - len(blob)
    assert 0 <= pad < 4, (pad, len(blob), bitmap_rel)
    blob += b"\x00" * pad
    assert len(blob) == 36 + bitmap_rel, (len(blob), 36 + bitmap_rel)
    blob += bitmap

    with open(out_path, "wb") as f:
        f.write(blob)
    return dict(glyphs=n, bitmap=len(bitmap), total=len(blob),
                range=(hex(lo), hex(hi)), line_height=line_height, base_line=base_line)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ttf", required=True)
    ap.add_argument("--index", type=int, default=0)
    ap.add_argument("--base", help="기존 폰트 .bin (코드포인트 합집합용)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--size", type=int, default=20)
    ap.add_argument("--line-height", type=int, default=0,
                    help="강제 line_height (0=소스 메트릭). 기존 폰트와 맞출 때 사용")
    ap.add_argument("--base-line", type=int, default=-1)
    ap.add_argument("--stats", help="결과 요약 JSON 경로")
    ap.add_argument("--cps", help="코드포인트 JSON(지정 시 이 집합만 생성 — 코퍼스 서브셋)")
    a = ap.parse_args()

    if a.cps:
        cps = set(json.load(open(a.cps, encoding="utf-8")))
        cps |= set(ASCII)
        cps = {c for c in cps if 0x20 <= c < 0xFFFE}
        cps = sorted(cps)
        print(f"서브셋 코드포인트 {len(cps)}개 ({a.cps})")
        base_info = {}
    else:
        cps = set(ASCII) | set(HANGUL)
        base_info = {}
        if a.base:
            old, base_info = parse_codepoints(a.base)
            cps |= old
            print(f"기존 폰트 코드포인트 {len(old)}개 (line_height {base_info['line_height']}, "
                  f"base_line {base_info['base_line']}, bpp {base_info['bpp']})")
        cps = sorted(c for c in cps if c < 0xFFFE)

    font = ImageFont.truetype(a.ttf, a.size, index=a.index)
    ascent, descent = font.getmetrics()
    print(f"소스: {font.getname()} size={a.size} ascent={ascent} descent={descent}")

    glyphs, skipped = render_glyphs(font, cps, ascent)

    line_height, base_line = ascent + descent, descent     # 이 gfx 렌더러는 base_line=디센트
    if a.line_height:
        line_height = a.line_height
        base_line = a.base_line if a.base_line >= 0 else base_info.get("base_line", descent)
        shift = ascent - (line_height - base_line)      # 기준선을 새 line box 에 맞춘다
        if shift:
            for g in glyphs:
                g["top"] -= shift
                g["ofs_y"] -= shift
            print(f"메트릭 강제: line_height={line_height} base_line={base_line} → ofs_y 보정 -{shift}px")

    bitmap, offsets = pack_bitmap(font, glyphs)
    info = build(font, glyphs, offsets, bitmap, line_height, base_line, a.out)
    info.update(source=f"{font.getname()}", skipped=[hex(c) for c in skipped[:20]],
                skipped_count=len(skipped))
    print(json.dumps(info, ensure_ascii=False))
    if a.stats:
        json.dump(info, open(a.stats, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
