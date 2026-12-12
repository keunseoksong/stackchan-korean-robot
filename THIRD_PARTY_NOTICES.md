# Third-party notices / 서드파티 고지

This repository is released under the MIT license (see `LICENSE`) for the code we wrote.
It also contains or depends on the third-party components listed below. Their licenses apply to
their own parts, and the notices here are kept so redistributors can comply with them.

이 저장소의 **자체 작성 코드**는 MIT(아래 `LICENSE`)다. 함께 들어 있거나 의존하는 서드파티 구성요소는
아래 목록의 라이선스를 따르며, 재배포 시 고지 의무를 지킬 수 있도록 이 파일을 함께 둔다.

| Component | License | How it is used here |
|---|---|---|
| xiaozhi-esp32 (firmware, `firmware/main/`) | MIT | **modified source** (our patches) |
| xiaozhi-esp32-server (`upstream-server/`) | MIT | **modified source** (our plugins + core edits) |
| Espressif ESP-IDF & managed components | Apache-2.0 / MIT (per component) | fetched by the component manager, not vendored |
| Silero VAD | MIT | model downloaded separately (`upstream-server/models/snakers4_silero-vad`) |
| **Noto Sans CJK KR** (`firmware/main/main/boards/m5stack/stackchan/assets/font/*.bin`) | **SIL OFL 1.1** | **derived work** — subset bitmaps committed in this repo |
| `lv_font_conv` | MIT | build-time font generator only |
| PySide6 | LGPL-3.0 | runtime dependency of the reader/tray (not bundled) |
| pystray, Pillow | LGPL-3.0 / HPND | runtime dependencies of the tray (not bundled) |

### Font — SIL OFL 1.1 (read this if you redistribute)

`firmware/main/main/boards/m5stack/stackchan/assets/font/font_puhui_kr_*.bin` are **not** the upstream PuHuiTi
assets: the file names were kept only because the asset loader looks them up by name. Their content was
generated with `lv_font_conv` from **Noto Sans CJK KR**.

- The full license text is included at [`firmware/main/main/boards/m5stack/stackchan/assets/font/OFL.txt`](firmware/main/main/boards/m5stack/stackchan/assets/font/OFL.txt).
- OFL requires the copyright notice and license to travel with the font. Keep `OFL.txt` next to the blobs
  (or reproduce it in your distribution notices).
- The font may be bundled with software and sold as part of a larger product, but must not be sold on its own.
- "Noto" is a trademark of Google LLC; this project is not affiliated with or endorsed by Google.

Notes
- LGPL components (PySide6, pystray) are imported at runtime and not redistributed here. If you ship a frozen
  build that bundles them, include their LGPL notices and keep them replaceable (dynamic linking).
