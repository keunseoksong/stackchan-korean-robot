#!/usr/bin/env python3
"""생성한 폰트(.bin)를 gfx 렌더러와 같은 규칙으로 그려 PNG 로 확인한다.

gfx_font_lv_get_pixel_value 와 동일하게 4bpp/비트 패킹을 해석하고,
glyph_dsc 의 ofs_x/ofs_y/adv_w 를 그대로 적용해 라인을 배치한다.
"""
import struct
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from PIL import Image, ImageDraw

FONT = sys.argv[1] if len(sys.argv) > 1 else "font_puhui_kr_20_4.bin"
OUT = sys.argv[2] if len(sys.argv) > 2 else "font_preview.png"
TEXT = sys.argv[3] if len(sys.argv) > 3 else "가사 테스트 라인 ABC 123 가나다라마바사"

d = open(FONT, "rb").read()
base = struct.unpack_from("<I", d, 24)[0]
line_height = struct.unpack_from("<i", d, 12)[0]
base_line = struct.unpack_from("<i", d, 16)[0]
gb, gd, cm, kern = struct.unpack_from("<IIII", d, base)
ks, bits, stride = struct.unpack_from("<HHB", d, base + 16)
cmap_num, bpp = bits & 0x1FF, (bits >> 9) & 0xF
cmaps_abs = base + cm
bitmap_abs = base + gb
gdsc_abs = base + gd

lookup = {}
for i in range(cmap_num):
    rs, rl, gs, ul, gol, ll, t, pad = struct.unpack_from("<IHHIIHBB", d, cmaps_abs + i * 20)
    if t in (0, 2):
        for k in range(rl):
            lookup[rs + k] = gs + k
    else:
        offs = struct.unpack_from("<%dH" % ll, d, cmaps_abs + ul)
        for k, rcp in enumerate(offs):
            lookup[rs + rcp] = gs + k


def glyph(cp):
    gid = lookup.get(cp)
    if gid is None:
        return None
    bi, adv, bw, bh, ox, oy = struct.unpack_from("<IIHHhh", d, gdsc_abs + gid * 16)
    return dict(bi=bi, adv=adv, bw=bw, bh=bh, ox=ox, oy=oy)


def pixel(g, x, y):
    bit = (y * g["bw"] + x) * 4
    byte = d[bitmap_abs + g["bi"] + bit // 8]
    v = (byte >> 4) & 0xF if bit % 8 == 0 else byte & 0xF
    return v * 17


width = 340
img = Image.new("L", (width, line_height * 3 + 10), 0)
dr = ImageDraw.Draw(img)


def draw_line(text, top):
    pen = 2
    for ch in text:
        g = glyph(ord(ch))
        if not g:
            pen += 10
            continue
        for y in range(g["bh"]):
            for x in range(g["bw"]):
                v = pixel(g, x, y)
                if v:
                    dr.point((pen + g["ox"] + x, top + g["oy"] + y), fill=v)
        pen += g["adv"] / 16.0


draw_line(TEXT, 2)
draw_line("가나다 ABC 123", line_height + 2)
draw_line("사랑해 ♥ 010 ABC 가나다", line_height * 2 + 2)
img.save(OUT)
print(f"saved {OUT} ({width}x{img.height}) line_height={line_height} base_line={base_line} "
      f"glyphs={len(lookup)} bpp={bpp}")
