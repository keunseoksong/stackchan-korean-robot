# StackChan 소스 정본

모든 소스는 이 폴더에 있다. `D:\Stackchan` 전체가 백업 대상이다.

## 구조

```
D:\Stackchan\
  source\                     ← 소스 정본 (여기만 고치면 된다)
    tray\                     트레이 앱 (PyInstaller onedir, windowed)
      launcher.py             트레이 아이콘·메뉴, 서버 기동/감시, 볼륨 창
      reader_window.py        낭독창 (Tkinter, 다크테마)
      requirements_stackchan.txt
      StackChan.spec          (빌드 시 자동 생성)
    plugins\                  xiaozhi-server 플러그인 (apply_custom 이 복사)
      play_music.py           음악 재생·춤·LED·look_at(카메라)
      read_text.py            낭독 제어(/reader/control: list/play/pause/stop/delete)
      kw_intent.py            키워드 의도 분류
      michel_stt.py           STT 후처리
      volume_control.py       볼륨 명령
      face_track.py           얼굴 추적 (현재 훅 비활성)
    reader_pyside\            낭독 전처리 엔진 (reader.py 를 read_text 가 import)
      reader.py               텍스트 정규화·문단 분할 (3540 TextPrep 계열)
      reader_ui.py, reader_app.py
    _build\                   PyInstaller 작업 폴더 (임시, 지워도 됨)
  build_tray.bat              소스 → exe 빌드 + 배포
  apply_custom.bat            source\plugins → 서버 반영 + config.yaml 생성
  StackChan.exe               배포본 (이름 고정: 바로가기·자동실행이 이 경로를 봄)
  _internal\                  exe 런타임
  custom\                     (비었음 — 2026-12-12 소스를 source 로 통합)
  read\                       낭독 문서 + _trash
  src\main\xiaozhi-server\    서버 본체 (외부 프로젝트, 직접 수정 금지)
  runtime\                    서버 실행용 임베디드 파이썬
  logs\                       build.log 등
```

## 작업 순서

**낭독창/트레이를 고칠 때**
1. `source\tray\*.py` 수정
2. 트레이에서 **종료**
3. `D:\Stackchan\build_tray.bat` 실행 (2~4분)
4. `StackChan.exe` 실행 — **실행은 항상 사용자가 직접**

**플러그인(음악·낭독·STT)을 고칠 때**
1. `source\plugins\*.py` 수정
2. `D:\Stackchan\apply_custom.bat` 실행
3. 서버(트레이) 재시작

## 함정

| 증상 | 원인 | 대응 |
|---|---|---|
| 빌드 후에도 이전 동작 | 배포 대상 exe 가 실행 중이라 복사 실패 | 트레이 **종료** 후 재빌드 |
| 낭독창에 파일 추가해도 목록에 없음 | exe 내부 `_internal\read` 에 저장 | `_home()` 사용(v6부터 수정) |
| 목록에서 빼도 다시 나타남 | GUI만 지우고 파일이 남음 | `delete` 액션으로 `read\_trash` 이동 |
| `scp` 후에도 파일 크기 그대로 | 원격 경로를 작은따옴표로 감쌈 | `scp ... 'user@host:path with space/file'` 또는 `"path"` 확인 |
| 소스 수정이 exe에 안 들어감 | 바이트 수로 확인 안 함 | 빌드 전후 파일 크기 비교 |

## 빌드 환경

- 빌드 파이썬: `H:\AI_Models\MichelVoice_BackUP\BUILD TOOL\python\Scripts\python.exe` (3.12, PyInstaller 6.22.3, pystray, pillow, tkinterdnd2, tkinter 포함)
- `runtime\python.exe`(3.13 임베디드)에는 **tkinter 가 없어** 빌드 불가 — 서버 실행 전용

## 백업 규칙

`H:\AI_Models\MichelVoice_BackUP\Stackchan_backup\<YYYY-MM-DD_HHMM>\`
- `server\` = **D:\Stackchan 전체** (source·custom·src·runtime·read·_internal 포함)
- `firmware\` = xiaozhi.bin + 보드 소스 + README
- 구버전 폴더 삭제는 **사용자가 직접** 한다.
