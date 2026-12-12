# Applying these firmware patches

Target: [xiaozhi-esp32](https://github.com/78/xiaozhi-esp32) (ESP-IDF 5.x, ESP32-S3, 16 MB flash).

```
main/                 <- our modified copies (same relative paths as upstream)
  application.cc            lyric state machine, playpos emitter, head-touch handler
  application.h
  display/emote_display.*   4-line lyric label, colours, face hide, emotion layout
  display/display.h
  audio/audio_service.*     rx/played frame counters, song anchor
  protocols/protocol.h      SendJson()
  boards/common/board.h     SetHeadPatActive / StartHeadNod virtuals
  boards/m5stack/stackchan/stackchan.cc   Si12T touch, servo neck, LED ring, idle motion
  boards/m5stack/stackchan/assets/font/   20 px / 30 px Korean fonts
  CMakeLists.txt            asset staging
tools/                <- font generation + metrics (lv_font_conv based)
```

Steps:
1. Check out upstream at the version you flashed.
2. Copy `main/` over it (keep upstream files we did not touch).
3. Build: `idf.py build` (needs `lv_font_conv` only if you regenerate fonts).
4. Flash app + assets:

```
py -3 -m esptool --chip esp32s3 -p COM3 -b 460800 --before default-reset --after hard-reset \
  write-flash --flash-mode dio --flash-size 16MB --flash-freq 80m \
  0x20000 build/xiaozhi.bin 0x800000 build/configured_assets.bin
```

Notes
- Board pin map is fixed by the StackChan body; do not remap pins.
- `managed_components/` is fetched by the component manager — never patch it in place; use the
  `boards/` and `main/` layers instead.
- Face/emotion assets are staged into `configured_assets.bin` (5 MB) at `0x800000`.
