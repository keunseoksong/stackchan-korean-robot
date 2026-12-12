# stackchan-korean-robot (한글 요약)

M5Stack CoreS3 + StackChan을 한국어 음성 컴패니언으로 쓰는 프로젝트. 노래방식 가사(4줄, 초록 하이라이트),
박자에 맞춘 LED 링, 음악 중 머리 고정 자세(`head.json`), 머리 쓰담 반응(Si12T 정전식)이 들어 있다.

| 구성 | 경로 |
|---|---|
| 로봇 펌웨어 패치 | `firmware/main/` (xiaozhi-esp32 수정분 + 폰트) |
| 서버 | `upstream-server/` (xiaozhi-esp32-server + 우리 플러그인 6개) |
| PC 쪽 | `server/tray`(트레이 메뉴), `server/reader`(낭독 PySide6), `bc250/`(브리지·음악 라이브러리·BPM) |

**포트**: 로봇→서버 WS 8010 · LLM 브리지 8778(bc-250) · TTS 8791 · STT 8792

**가사 싱크 원리**: 서버는 곡 시작 시 전체 스케줄을 한 번 보내고
(`{"type":"lyrics","dur":...,"lines":[{"t":..,"rows":[..]},...]}`), 로봇은 자기 오디오 프레임 카운터로
시계를 잡는다(`{"type":"playpos","rx":..,"played":..}`). 그래서 네트워크 지터나 2~5초 버퍼와 무관하다.

**포함하지 않는 것**: bin/전체롬 덤프, `build/`, `managed_components/`, 음악 캐시, 모델, 로그, 페르소나 프롬프트.
