# AGENT.md — orientation for an AI agent

## Three code bases, one flow
1. **Firmware** (`firmware/main/`) — ESP32-S3, ESP-IDF. Handles audio in/out, display, servos, LED,
   head touch, and *renders* lyrics from a schedule it received once.
2. **Server** (`upstream-server/`) — python asyncio. ASR/LLM/TTS providers are piped to the local
   stack; our business logic lives in `plugins_func/functions/*`.
3. **PC side** (`server/tray`, `server/reader`, `bc250/`) — tray menu (head pose, volume, reader),
   PySide6 reader window, bridge launcher, music library + BPM scan.

## Key entry points
```
upstream-server/app.py                                  server bootstrap
upstream-server/core/connection.py                      websocket routing (_route_message)
upstream-server/plugins_func/functions/play_music.py     song pick -> stream -> lyrics schedule -> LED/head
upstream-server/plugins_func/functions/face_track.py     camera face following (optional)
upstream-server/plugins_func/functions/kw_intent.py      keyword intent (music on/off, volume, exit)
upstream-server/plugins_func/functions/michel_stt.py     ASR wrapper (local :8792)
upstream-server/plugins_func/functions/read_text.py      long-form reading with pause/resume
firmware/main/application.cc                             lyric state machine, playpos emitter
firmware/main/display/emote_display.cc                   lyric label layout/colors, face layer hide
firmware/main/boards/m5stack/stackchan/stackchan.cc      Si12T touch, servo neck, LED ring, idle motion
server/tray/launcher.py                                  tray menu (incl. head pose -> head.json)
bc250/stackchan_bridge_launcher.py                       bc-250 side: launches bridge with robot profile
bc250/music_lib.py                                       sqlite music index, /music/* API
```

## Configuration you must not break
- `config.yaml` -> `selected_module`: `ASR: MichelSTT`, `LLM: MitchellLLM`, `TTS: MichelTTS`,
  `VAD: SileroVAD`, `VLLM: LocalGemma`, `Intent: kw_intent`.
- `MichelTTS`/`MichelSTT` point at `:8791` / `:8792` on the GPU box.
- `MitchellLLM` points at the bridge `:8778` with model id `michel-local`.
- `head.json` (repo-external, next to the tray exe) holds the music head pose.
- Persona/system prompt: **user-local, not in this repo.**

## Debugging order
1. Robot offline? `:8010` listening + server log.
2. No voice? `:8792/health`, then `:8791/health`.
3. Lyrics drift? Compare `playpos.played` with the line time; drift means the anchor frame was taken
   late (song_start must precede the first audio frame).
4. Lyrics missing on screen? Check `{"type":"lyrics"}` reached the robot (server log), then the label
   layout (`emote_display.cc`, 4 rows max, 20 px font).
5. Head does not stay put? `head.json` exists and `_fix_head()` runs at song start.
6. Head pat ignored? Only reacts in idle; check the Si12T poll log line `head touch DOWN/UP`.

## Pitfalls already paid for
- `pystray` only accepts 1- or 2-argument menu actions — a 3-arg lambda kills the tray on start.
- PyInstaller frozen tray: `view_image` may be absent from the bundled PIL; guard it.
- Fonts must be produced by `lv_font_conv`; the hand-written generator produced vertical-striped glyphs.
- Do not call MCP tools per lyric line: it stalls the socket.
- `managed_components/`, `build/`, `sdkconfig*`: generated, never hand-edited.
