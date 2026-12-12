> 🤖 **AI 작성 문서 / AI-generated documentation**
> 이 문서는 **AI 에이전트**가 코드·로그·실측값을 근거로 작성했습니다. 내용이 실제 동작과 다르면 코드를 우선하세요.
> This README was written by an **AI agent** from the actual code and measured logs. When in doubt, trust the code.

---

# stackchan-korean-robot

---

# 🇰🇷 한국어

## 개요
**M5Stack CoreS3 + StackChan** 데스크 로봇을 한국어 음성 컴패니언으로 쓰는 프로젝트. 노래방식 가사(4줄, 초록
하이라이트), 박자에 맞춘 LED 링, 음악 중 머리 고정 자세, 머리 쓰담 반응이 들어 있다.

| 구성 | 경로 | 내용 |
|---|---|---|
| 펌웨어 패치 | `firmware/main/` | [xiaozhi-esp32](https://github.com/78/xiaozhi-esp32) 수정분(디스플레이·가사·터치·서보·오디오 카운터) + 폰트 |
| 서버 | `upstream-server/` | [xiaozhi-esp32-server](https://github.com/xinnan-tech/xiaozhi-esp32-server) + **우리 플러그인**(`play_music`, `face_track`, `kw_intent`, `michel_stt`→`stt`, `read_text`, `volume_control`) |
| PC 쪽 | `server/tray`, `server/reader`, `bc250/` | 트레이 메뉴(머리 자세·볼륨·낭독), PySide6 낭독 창, 브리지 런처·음악 라이브러리·BPM 스캔 |

## 전체 흐름

```
 StackChan (ESP32-S3)                Windows GPU 박스               bc-250 (상시)
 ┌──────────────────┐  WS :8010   ┌────────────────────────┐  HTTP  ┌──────────────────┐
 │ xiaozhi 펌웨어    │ ──────────▶ │ xiaozhi-server (python)│ ─────▶ │ 브리지 :8778      │
 │  · VAD/Opus      │ ◀────────── │  · ASR  -> :8792       │ ◀───── │  · LLM 선택       │
 │  · 가사 렌더      │             │  · LLM  -> :8778       │        │  · 음악 라이브러리 │
 │  · 서보/LED      │             │  · TTS  -> :8791       │        │  · /music/* API   │
 └──────────────────┘             └────────────────────────┘        └──────────────────┘
```

## 포트

| 포트 | 위치 | 용도 |
|---|---|---|
| 8010 | GPU 박스 | xiaozhi-server 웹소켓(로봇 접속) |
| 8778 | bc-250 | LLM 브리지(OpenAI 호환, 모델 id `michel-local`) |
| 8791 / 8792 | GPU 박스 | TTS / STT — [`local-voice-server`](https://github.com/keunseoksong/local-voice-server) |

## 핵심 기능
- **가사 싱크** — 서버가 곡 시작 때 스케줄을 한 번에 보내고
  `{"type":"lyrics","dur":223.0,"lines":[{"t":15.2,"rows":["...","..."]}]}`,
  로봇은 자기 오디오 프레임 카운터로 시계를 잡는다(`{"type":"playpos","rx":..,"played":..}`).
  그래서 네트워크 지터·2~5초 버퍼와 무관하게 정확하다. 줄은 최대 4행으로 감싸고, 부르는 줄은 초록·나머지는 흰색.
- **음악 중 머리 자세** — `head.json`(`{"yaw":-20,"pitch":20}`)을 곡 시작 때 읽는다. 트레이 메뉴가 이 파일을 쓴다.
- **머리 쓰담** — 머리 위 Si12T 정전식 센서(I2C `0x68`, 3존, 50ms 폴링, 3회 디바운스).
  쓰담으면 idle 흔들기 정지 + `loving`, 손 떼면 5초 `happy` + 끄덕임 후 아이들 복귀.
- **LED 링** — 곡 박자에 맞춰 4박 × 6색 팔레트로 순환(느린 랜덤워크 방식 폐기).
- **얼굴 레이어 숨김** — 가사가 떠 있는 동안 표정 레이어를 가려 글자와 겹치지 않게.
- **한국어 폰트** — Noto Sans CJK KR을 `lv_font_conv`로 서브셋(UI 20px, 30px 변형). 직접 만든 생성기는
  비트맵 행 패킹이 깨져 ASCII가 무너져서 폐기.

## 펌웨어 적용
`firmware/main/`는 upstream과 같은 상대 경로 구조다. 같은 버전의 `xiaozhi-esp32`에 덮어쓰고 폰트를
`firmware/main/main/boards/m5stack/stackchan/assets/font/`에 넣은 뒤 `idf.py build`.

플래시 배치(16MB):
```
0x20000   xiaozhi.bin            (앱)
0x800000  configured_assets.bin  (폰트 + 표정 자산)
```

## 포함하지 않는 것
bin/전체롬 덤프, `build/`, `managed_components/`, `music_cache/`, 모델 가중치, 로그, 페르소나 프롬프트.

---

# 🇬🇧 English

A **M5Stack CoreS3 + StackChan** desk robot turned into a Korean voice companion with a
karaoke-style music player: synced 4-line lyrics, beat-coloured LED ring, a fixed "watching you"
head pose, and a capacitive head-pat reaction on top of the head.

Three parts live here:

| Part | Path | What |
|---|---|---|
| Robot firmware patches | `firmware/main/` | our changes to [xiaozhi-esp32](https://github.com/78/xiaozhi-esp32) (display, lyrics, touch, servos, audio counters) |
| Server | `upstream-server/` | [xiaozhi-esp32-server](https://github.com/xinnan-tech/xiaozhi-esp32-server) python server + **our** plugins (`play_music`, `face_track`, `kw_intent`, `michel_stt`, `read_text`, `volume_control`) |
| PC side | `server/tray`, `server/reader`, `bc250/` | tray launcher (menu: head pose/volume/reader), PySide6 reader, bridge launcher + music library + BPM scan |

### Runtime topology

```
 StackChan (ESP32-S3)                    Windows GPU box                 bc-250 (always-on)
 ┌──────────────────┐   WS  :8010   ┌────────────────────────┐   HTTP   ┌──────────────────┐
 │ xiaozhi firmware │ ────────────▶ │ xiaozhi-server (python)│ ────────▶ │ bridge :8778     │
 │  · VAD/Opus      │ ◀──────────── │  · ASR  -> :8792       │ ◀──────── │  · LLM selection │
 │  · lyrics render │               │  · LLM  -> :8778       │           │  · music library │
 │  · servos/LED    │               │  · TTS  -> :8791       │           │  · /music/* API  │
 └──────────────────┘               └────────────────────────┘           └──────────────────┘
```

### Ports

| Port | Where | Purpose |
|---|---|---|
| 8010 | GPU box | xiaozhi-server websocket (robot connects here) |
| 8778 | bc-250 | LLM bridge (OpenAI-compatible `michel-local`) |
| 8791 / 8792 | GPU box | TTS / STT — see [`local-voice-server`](https://github.com/keunseoksong/local-voice-server) |
| 7860? – | — | not used: the Gradio UI was removed from this deployment |

### Features worth knowing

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

### Firmware: how the patches apply

`firmware/main/` mirrors the upstream tree (`main/application.cc`, `main/display/*`,
`main/boards/m5stack/stackchan/stackchan.cc`, ...). Copy them over a clean
`xiaozhi-esp32` checkout of the same version, drop the fonts into
`firmware/main/main/boards/m5stack/stackchan/assets/font/`, then `idf.py build`.

Flash layout used here (16 MB):

```
0x20000   xiaozhi.bin            (app)
0x800000  configured_assets.bin  (fonts + emote assets)
```

### Not included

Binaries (`xiaozhi.bin`, `configured_assets.bin`, full flash dumps), `build/`, `managed_components/`,
`music_cache/`, model weights, logs, and any persona/system-prompt text.

### Related repositories
- [`local-voice-server`](https://github.com/keunseoksong/local-voice-server) — TTS/STT
- [`local-voice-assistant`](https://github.com/keunseoksong/local-voice-assistant) — bridge, PWA, phone app
- [`vector-korean-wirepod`](https://github.com/keunseoksong/vector-korean-wirepod) — the other robot on the same stack

Protocol details: [`docs/PROTOCOL.md`](docs/PROTOCOL.md) · Agent guide: [`docs/AGENT.md`](docs/AGENT.md) · Models: [`docs/MODELS.md`](docs/MODELS.md)

---

# License / 라이선스

- **Our code**: MIT — see [`LICENSE`](LICENSE).
- **Third-party components** (bundled source, runtime deps, fonts, models): see
  [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md). Each part keeps its own license; nothing here is
  GPL/AGPL, so MIT + Apache-2.0 + OFL components combine without copyleft conflict.
- **Models are not distributed** — download links only (`docs/MODELS.md`). Model licenses (Apache-2.0 for
  Qwen3-TTS, MIT for Whisper weights) apply to whoever downloads them.

자체 코드는 MIT, 서드파티는 각자의 라이선스를 따릅니다(고지는 `THIRD_PARTY_NOTICES.md`).
모델 가중치는 저장소에 포함하지 않고 링크만 제공합니다 — 가중치 라이선스는 내려받는 사람에게 적용됩니다.
