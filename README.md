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

## 기능 상세

### 1) 음성 대화 (실시간 응답)

로봇 화면을 한 번 터치하면 턴이 열린다. 로봇이 업링크 오디오에 VAD(Silero, `min_silence_duration_ms: 1200`)를
걸고 말이 끝나면 Opus 프레임을 서버로 보낸다. 서버는 `michel_stt` provider로 `POST :8792/stt?language=ko`
(PCM16LE 16 kHz, 비스트리밍)에 넘겨 텍스트를 받고, 의도 분류(`kw_intent`, 키워드) 또는 LLM(`:8778`,
모델 `michel-local`, `max_tokens: 1500`)으로 답을 만든 뒤 `:8791` TTS로 스트리밍 합성해 로봇 스피커로 보낸다.
응답의 감정 태그는 표정으로 매핑되고, 아이들 상태에서는 8~24초마다 표정이 바뀐다.

- **의도가 왜 키워드인가** — 로컬 LLM이 JSON `function_call` 출력을 따라오지 못해서(실측: 자연어 응답 + 25.8초)
  음악·낭독·카메라 의도는 `kw_intent`가 즉시 판정하고, 곡 선택(LLM)만 브리지 `/music/play`가 맡는다.
- 터치로 언제든 턴을 끊을 수 있고, 낭독 중 터치는 정지가 아니라 **일시정지**로 처리된다.

### 2) 카메라 — "이거 뭐야" · 얼굴 추적

"이거 뭐야·이게 뭐야·봐줘" 같은 발화( STT가 "이거몰라"로 받아쓰는 변형까지 )를 `kw_intent`의 `LOOK_WORDS`가
잡으면 플러그인 `look_at`이 MCP 툴 `self_camera_take_photo`로 촬영한다. base64 JPEG을 비전 모델에 넘겨
"무엇이 보이는지, 한두 문장, 사실만, 역할극 없이"를 받아 **그 문장을 그대로 TTS로 읽는다.**
촬영에 실패하면 "사진을 못 찍었어. 다시 해볼래?"로 끝난다.

`face_track.py`는 별개로 주기적으로 스냅샷을 받아 **cv2 YuNet**으로 얼굴을 찾고 `neck.set_angles`로 고개를
돌린다. 대화·음악·낭독 중에는 건너뛴다(서보 충돌 방지).

### 3) 문서 낭독

"읽어줘"라고 하면 `read/` 폴더의 최근 문서를 **이어서** 읽는다. 위치는 `read/_state.json`에 파일
슬러그별 '문장' 인덱스로 남는다. PC 쪽(트레이·낭독 창)은 HTTP로 제어한다.

```
POST /reader/control
{"action": "play|pause|resume|stop|speed|status|list|preview|delete",
 "file": "문서.txt", "offset": 120, "speed": 1.0}
```

- 문장을 `CHUNK_TARGET 90자` 목표로 병합(최대 120자, 대화 턴 60자, 최소 40자)해 TTS 큐에 넣는다.
- **로봇 앞 큐를 2.0초 이하로 유지**(`_SEND_AHEAD_SEC`)한다 — 그래야 정지·일시정지가 즉시 먹고
  화면 하이라이트가 소리와 같이 간다.
- 낭독 중에는 로봇 마이크 입력을 무시한다(자기 목소리를 주워 새 턴을 여는 것 방지).
- 속도는 `read/_speed.txt`에 저장돼 다음 낭독에도 유지된다.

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

### Feature details

#### 1) Voice conversation (real time)

One touch on the robot screen opens a turn. The robot runs VAD on the uplink audio (Silero,
`min_silence_duration_ms: 1200`), and when you stop speaking it sends the Opus frames to the server.
The server hands them to the `michel_stt` provider (`POST :8792/stt?language=ko`, PCM16LE 16 kHz,
non-streaming), classifies the intent (`kw_intent`, keywords) or asks the LLM (`:8778`, model
`michel-local`, `max_tokens: 1500`), then streams TTS from `:8791` back to the robot speaker.
Emotion tags in the reply are mapped to faces; in idle the face changes every 8–24 s.

- **Why keyword intents** — the local LLM cannot follow JSON `function_call` output (measured: natural-language
  answer + 25.8 s), so music / reading / camera intents are decided instantly by `kw_intent`, and only song
  selection (LLM) goes through the bridge's `/music/play`.
- A touch aborts the turn at any time; a touch while reading means **pause**, not stop.

#### 2) Camera — "what is this?" and face tracking

When `kw_intent`'s `LOOK_WORDS` match ("what is this", "look at this", including the common ASR variants),
the `look_at` tool takes a photo through the MCP tool `self_camera_take_photo`, sends the base64 JPEG to the
vision model and **reads the resulting sentence aloud** (one or two sentences, facts only, no role-play).
A failed capture ends with "사진을 못 찍었어. 다시 해볼래?".

`face_track.py` is separate: it snapshots periodically, finds faces with **cv2 YuNet** and turns the neck via
`neck.set_angles`. It is skipped during conversation, music and reading to avoid servo fights.

#### 3) Document reading (read_text)

"읽어줘" resumes the most recent document in `read/`. The position is stored per file slug (sentence index) in
`read/_state.json`. The PC side (tray / reader window) drives it over HTTP:

```
POST /reader/control
{"action": "play|pause|resume|stop|speed|status|list|preview|delete",
 "file": "doc.txt", "offset": 120, "speed": 1.0}
```

- Sentences are merged toward `CHUNK_TARGET 90` chars (max 120, dialog turns 60, min 40) before entering the TTS queue.
- The **queue ahead of the robot is kept under 2.0 s** (`_SEND_AHEAD_SEC`) so pause/stop is immediate and the
  on-screen highlight stays with the audio.
- The robot microphone is ignored while reading (it would otherwise pick up its own voice and open a new turn).
- Reading speed is persisted in `read/_speed.txt`.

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
