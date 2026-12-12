# stackchan-korean-robot

A **M5Stack CoreS3 + StackChan** desk robot turned into a Korean voice companion with a
karaoke-style music player: synced 4-line lyrics, beat-coloured LED ring, a fixed "watching you"
head pose, and a capacitive head-pat reaction on top of the head.

Three parts live here:

| Part | Path | What |
|---|---|---|
| Robot firmware patches | `firmware/main/` | our changes to [xiaozhi-esp32](https://github.com/78/xiaozhi-esp32) (display, lyrics, touch, servos, audio counters) |
| Server | `upstream-server/` | [xiaozhi-esp32-server](https://github.com/xinnan-tech/xiaozhi-esp32-server) python server + **our** plugins (`play_music`, `face_track`, `kw_intent`, `michel_stt`, `read_text`, `volume_control`) |
| PC side | `server/tray`, `server/reader`, `bc250/` | tray launcher (menu: head pose/volume/reader), PySide6 reader, bridge launcher + music library + BPM scan |

## Runtime topology

```
 StackChan (ESP32-S3)                    Windows GPU box                 bc-250 (always-on)
 ┌──────────────────┐   WS  :8010   ┌────────────────────────┐   HTTP   ┌──────────────────┐
 │ xiaozhi firmware │ ────────────▶ │ xiaozhi-server (python)│ ────────▶ │ bridge :8778     │
 │  · VAD/Opus      │ ◀──────────── │  · ASR  -> :8792       │ ◀──────── │  · LLM selection │
 │  · lyrics render │               │  · LLM  -> :8778       │           │  · music library │
 │  · servos/LED    │               │  · TTS  -> :8791       │           │  · /music/* API  │
 └──────────────────┘               └────────────────────────┘           └──────────────────┘
```

## Ports

| Port | Where | Purpose |
|---|---|---|
| 8010 | GPU box | xiaozhi-server websocket (robot connects here) |
| 8778 | bc-250 | LLM bridge (OpenAI-compatible `michel-local`) |
| 8791 / 8792 | GPU box | TTS / STT — see [`local-voice-server`](https://github.com/keunseoksong/local-voice-server) |
| 7860? – | — | not used: the Gradio UI was removed from this deployment |

## Features worth knowing

- **Karaoke lyrics.** Server sends the whole schedule once
  `{"type":"lyrics","dur":223.0,"lines":[{"t":15.2,"rows":["...","..."]},...]}`,
  the firmware keeps its own clock from the audio frame counter it reports
  (`{"type":"playpos","rx":<bytes>,"played":<frames>}`), so sync is independent of network jitter
  and of the 2–5 s stream buffer. Rows are wrapped to at most 4 lines; the sung line is green,
  the rest white, on a black label.
- **Head pose for music** is external: `head.json` (`{"yaw":-20,"pitch":20}`) read at every song
  start; the tray menu writes that file.
- **Head pat.** Si12T capacitive sensor (I2C `0x68`, 3 zones, 50 ms poll, 3-sample debounce) on top of
  the head: pat → idle wiggle stops + `loving`; release → 5 s `happy` + nod → back to idle.
- **LED ring** follows the song's beat (4-beat bar, palette of six colours) instead of a slow random walk.
- **Face layer** is hidden while lyrics are on screen (no emoji behind the text).
- **Korean font** is generated from Noto Sans CJK KR with `lv_font_conv` (20 px UI + 30 px variant) —
  the hand-rolled generator was discarded because its bitmap row packing corrupted ASCII glyphs.

## Firmware: how the patches apply

`firmware/main/` mirrors the upstream tree (`main/application.cc`, `main/display/*`,
`main/boards/m5stack/stackchan/stackchan.cc`, ...). Copy them over a clean
`xiaozhi-esp32` checkout of the same version, drop the fonts into
`main/boards/m5stack/stackchan/assets/font/`, then `idf.py build`.

Flash layout used here (16 MB):

```
0x20000   xiaozhi.bin            (app)
0x800000  configured_assets.bin  (fonts + emote assets)
```

## Not included

Binaries (`xiaozhi.bin`, `configured_assets.bin`, full flash dumps), `build/`, `managed_components/`,
`music_cache/`, model weights, logs, and any persona/system-prompt text.

## Related repositories
- [`local-voice-server`](https://github.com/keunseoksong/local-voice-server) — TTS/STT
- [`local-voice-assistant`](https://github.com/keunseoksong/local-voice-assistant) — bridge, PWA, phone app
- [`vector-korean-wirepod`](https://github.com/keunseoksong/vector-korean-wirepod) — the other robot on the same stack

Protocol details: [`docs/PROTOCOL.md`](docs/PROTOCOL.md) · Agent guide: [`docs/AGENT.md`](docs/AGENT.md) · Models: [`docs/MODELS.md`](docs/MODELS.md)
