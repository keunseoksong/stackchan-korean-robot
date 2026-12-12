# -*- coding: utf-8 -*-
"""StackChan 낭독 플러그인 + HTTP 제어 API.

정본(3540 음성비서 reader.py / reader_ui.py)의 구조를 그대로 옮기고
'소리를 내는 장치'만 PC 스피커 → 로봇 스피커로 바꾼 구현.

- 음성: "읽어줘" → read/ 폴더의 최근 문서를 이어서 낭독
- HTTP: POST /reader/control
        {"action":"play|pause|resume|stop|speed|status|list|preview|delete",
         "file":"...", "offset": n, "speed": 1.0}
- 이어읽기 위치는 read/_state.json (파일 슬러그별 '문장' 인덱스)
- 낭독 중에는 로봇 마이크 입력을 무시한다(자기 소리를 주워 새 턴을 여는 것을 막는다)

로봇 경로에서 정본과 다를 수밖에 없는 두 곳만 다르다.
  ① 재생: soundcard 대신 xiaozhi TTS 큐(opus 24kHz/60ms)로 보낸다
  ② 버퍼: 정본은 로컬 버퍼지만 여기서는 '로봇 앞 큐'를 _SEND_AHEAD_SEC 이하로 유지한다
     (그래야 정지·일시정지가 즉시 먹고, 하이라이트가 소리와 같이 간다)
"""
import asyncio
import json
import os
import re
import shutil
import sys
import time
import traceback

from plugins_func.register import register_function, ToolType, ActionResponse, Action

TAG = "read_text"

# 2026-12-12: 청크·버퍼 정책은 음성비서 낭독창(reader.py / reader_ui.py) 값을 그대로 쓴다.
#   CHUNK_TARGET=90, CHUNK_MAX=120, DIALOG_CHUNK_MAX=60, MIN_CHUNK_CHARS=40
#   BUFFER_START_SEC=30, BUFFER_AHEAD_SEC=45, BUFFER_MAX_CHUNKS=24
#   (아래 _reader import 뒤에서 실제 값을 읽어 PREFETCH_Q 를 정한다)

BASE = os.environ.get("STACKCHAN_HOME", r"D:\Stackchan")
READ_DIR = os.path.join(BASE, "read")
STATE_PATH = os.path.join(READ_DIR, "_state.json")
SPEED_PATH = os.path.join(READ_DIR, "_speed.txt")
READER_DIR = os.path.join(BASE, "source", "reader_pyside")

os.makedirs(READ_DIR, exist_ok=True)
if READER_DIR not in sys.path:
    sys.path.insert(0, READER_DIR)

try:
    import reader as _reader  # 전처리 엔진(3540 reader.py)
except Exception as e:  # pragma: no cover
    _reader = None
    print("[read_text] reader import failed: %s" % e, flush=True)

# 로봇 경로는 서버 TTS 큐를 '개수'로만 볼 수 있어 정본의 초 단위 버퍼를 환산한다.
# (청크 ≈ 90자 ≈ 11초 낭독 → 45초 / 11초 ≈ 4)
try:
    _AHEAD_SEC = float(_reader.BUFFER_AHEAD_SEC)
    _MAX_CHUNKS = int(_reader.BUFFER_MAX_CHUNKS)
except Exception:
    _AHEAD_SEC = 45.0
    _MAX_CHUNKS = 24
PREFETCH_Q = max(2, min(_MAX_CHUNKS, int(round(_AHEAD_SEC / 11.0))))
try:
    _START_SEC = float(_reader.BUFFER_START_SEC)
except Exception:
    _START_SEC = 30.0

# ── 로봇 전송 페이싱 ────────────────────────────────────────────────
# 오디오는 24kHz/60ms opus 프레임으로 인코딩되고, 서버의 rate controller 가
# 60ms/패킷으로 로봇에 내보낸다. 그래서 '큐에 넣은 만큼'이 곧 로봇이 앞서
# 받아둔 재생 시간이다. 정본의 45초를 그대로 밀어넣으면 정지가 45초 늦고
# 하이라이트가 소리보다 45초 앞서 달린다 → 큐를 2초 이하로 유지한다.
# (합성이 재생보다 1.35배 빠르므로 2초면 마르지 않는다 — 실측 RTF 0.74)
_SEND_AHEAD_SEC = 2.0
_ENC_FRAME_SEC = 0.06   # opus 1패킷 = 60ms


# ---------------------------------------------------------------- state

def _load_state() -> dict:
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_state(st: dict) -> None:
    try:
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
    except Exception as e:
        print("[read_text] state save failed: %s" % e, flush=True)


def _read_speed() -> float:
    try:
        with open(SPEED_PATH, "r", encoding="utf-8") as f:
            v = float(f.read().strip())
    except Exception:
        v = 1.0
    return max(0.6, min(2.2, v))


def _write_speed(v: float) -> float:
    v = max(0.6, min(2.2, float(v)))
    try:
        with open(SPEED_PATH, "w", encoding="utf-8") as f:
            f.write(str(v))
    except Exception:
        pass
    return v


def _load_chunks(path: str):
    """문서 → (문장목록, 청크목록).

    청크 규칙은 음성비서 낭독창(reader.build_chunks)과 완전히 동일하다.
      · 문장을 CHUNK_TARGET(90자) 목표로 병합, 최대 CHUNK_MAX(120자)
      · 서술끼리는 같은 문단에서만, 대사끼리는 문단을 넘어 병합(최대 60자)
      · 각 청크는 i0~i1 문장 범위를 가진다 → 하이라이트를 문장 단위로 넘길 수 있다
    """
    if _reader is None:
        raise RuntimeError("reader.py 미로드")
    text = _reader.extract_text(path)
    try:
        text = _reader.rejoin_paragraphs(text)
    except Exception:
        pass
    try:
        text = _reader.join_hardwrap(text)
    except Exception:
        pass

    sents = []
    try:
        sents = _reader.split_sentences(text)
    except Exception:
        sents = [{"i": n, "p": 0, "text": t}
                 for n, t in enumerate(re.split(r"\n\s*\n", text)) if t.strip()]
    out_s = []
    for s in sents:
        t = re.sub(r"[ \t]+", " ", (s.get("text") or "")).strip()
        if t:
            out_s.append({"i": len(out_s), "p": s.get("p", 0), "text": t})
    sents = out_s
    if not sents:
        return [], []

    try:
        chunks = _reader.build_chunks(sents, use_instruct=False)
    except Exception:
        chunks = [{"i0": n, "i1": n, "text": s["text"], "instruct": None}
                  for n, s in enumerate(sents)]
    # 빈 청크 방지
    chunks = [c for c in chunks if (c.get("text") or "").strip()]
    return sents, chunks


def _paragraphs(path: str) -> list:
    """호환용 — 청크 텍스트 목록(문서 길이·목록 표시에 사용)."""
    return [c["text"] for c in _load_chunks(path)[1]]


def _slug(path: str) -> str:
    name = os.path.splitext(os.path.basename(path))[0]
    return re.sub(r"[^\w가-힣-]+", "_", name)[:80] or "doc"


def _list_files() -> list:
    out = []
    for fn in sorted(os.listdir(READ_DIR)):
        if fn.startswith("_"):
            continue
        p = os.path.join(READ_DIR, fn)
        if os.path.isfile(p) and os.path.splitext(fn)[1].lower() in (".txt", ".md", ".pdf", ".docx"):
            out.append(p)
    return out


def _chunk_index_of(paras: list, sent_idx: int) -> int:
    """문장 인덱스를 담고 있는 청크 인덱스(없으면 0)."""
    try:
        sent_idx = int(sent_idx)
    except Exception:
        return 0
    for n, c in enumerate(paras):
        try:
            if int(c.get("i0", n)) <= sent_idx <= int(c.get("i1", n)):
                return n
        except Exception:
            continue
    for n, c in enumerate(paras):
        try:
            if int(c.get("i1", n)) >= sent_idx:
                return n
        except Exception:
            continue
    return 0


def _set_reading(conn, on: bool) -> None:
    """낭독 중 마이크 입력 차단 플래그(core/handle/receiveAudioHandle.py 가 본다)."""
    try:
        conn.reading_active = bool(on)
    except Exception:
        pass


def _queue_sec(conn) -> float:
    """서버 rate controller 큐에 쌓여 있는 '아직 재생 안 된' 오디오 초."""
    try:
        rc = getattr(conn, "audio_rate_controller", None)
        q = getattr(rc, "queue", None) if rc is not None else None
        if not q:
            return 0.0
        n = 0
        for item in list(q):
            try:
                if item and item[0] == "audio":
                    n += 1
            except Exception:
                n += 1
        return float(n) * _ENC_FRAME_SEC
    except Exception:
        return 0.0


# ---------------------------------------------------------------- engine

class ReadSession:
    def __init__(self):
        self.conn = None
        self.path = None
        self.slug = None
        self.paras = []
        self.sents = []
        self.idx = 0
        self.task = None          # _run 태스크
        self.prod = None          # _producer 태스크
        self.paused = False
        self.state = "idle"       # idle | preparing | playing | paused | done
        self.speed = 1.0
        self.current_text = ""
        self.first_pending = True
        self.playing_idx = 0
        self.generation = 0
        self.cache = {}           # ci -> (wav_bytes, dur)  미리 합성한 오디오
        self.inflight = set()     # 합성 중인 청크(중복 TTS 요청 방지)

    def ahead(self) -> float:
        """아직 재생하지 않은 캐시의 총 재생 길이(초)."""
        return float(sum(d for _w, d in self.cache.values())) if self.cache else 0.0

    def stop_task(self):
        self.generation += 1
        try:
            self.cache.clear()
        except Exception:
            pass
        try:
            self.inflight.clear()
        except Exception:
            pass
        for t in (self.task, self.prod):
            if t is not None:
                try:
                    t.cancel()
                except Exception:
                    pass
        self.task = None
        self.prod = None


_session = ReadSession()
_last_conn = None            # WS 가 끊겨도 트레이에서 마지막 연결을 쓸 수 있게 보관

_READ_SID = "read"  # 문서 전체가 하나의 sentence_id 를 쓴다(바뀌면 이전 메시지가 폐기된다)


def _chunk_of(text: str):
    """청크 텍스트 → 청크 인덱스(주변 우선 탐색)."""
    sess = _session
    t = (text or "").strip()
    if not t:
        return None
    lo = max(0, sess.idx - 8)
    hi = min(len(sess.paras), sess.idx + 8)
    for i in range(lo, hi):
        if (sess.paras[i].get("text") or "").strip() == t:
            return i
    for i, c in enumerate(sess.paras):
        if (c.get("text") or "").strip() == t:
            return i
    return None


def note_playing(text: str) -> None:
    """(호환용) TTS 텍스트 큐 경로에서 합성 시작한 청크를 알려줄 때 쓰던 훅.

    지금은 오디오를 직접 보내므로 base.py 의 호출은 사실상 발생하지 않는다.
    """
    sess = _session
    t = (text or "").strip()
    if not t:
        return
    sess.current_text = t


def _para_seconds(text: str) -> float:
    # 한국어 낭독 대략 초당 9~10자 → 여유 있게 8자/초로 잡는다.
    return max(1.5, len(text) / 8.0)


async def _synth_chunk(sess, ci: int, gen: int) -> bool:
    """정본 _fetch — 청크를 미리 합성해 캐시한다(reader.speak → prepare_audio)."""
    sess.inflight.add(ci)
    try:
        text = (sess.paras[ci].get("text") or "").strip()
        if not text:
            sess.cache[ci] = (b"", 0.0)
            return True
        wav = await asyncio.to_thread(_reader.speak, text)
        if not wav:
            raise RuntimeError("empty audio")
        # 정본과 동일: 무음 트림 + 8ms 페이드 + 청크 간 240ms 쉼 + 속도
        wav = await asyncio.to_thread(_reader.prepare_audio, wav, sess.speed)
        a, sr = _reader.read_wav(wav)
        dur = float(len(a)) / float(sr or 1)
        if gen != sess.generation:
            return False
        sess.cache[ci] = (wav, dur)
        return True
    except Exception as e:
        print("[read_text] synth failed ci=%d: %s" % (ci, e), flush=True)
        if gen == sess.generation:
            sess.cache[ci] = (b"", 0.0)
        return False
    finally:
        try:
            sess.inflight.discard(ci)
        except Exception:
            pass


async def _producer(sess, gen: int):
    """정본 _producer — BUFFER_AHEAD_SEC 를 유지하며 앞쪽 청크를 미리 합성한다."""
    ci = sess.idx
    while ci < len(sess.paras):
        if gen != sess.generation or sess.conn is None:
            return
        while sess.paused and gen == sess.generation:
            await asyncio.sleep(0.2)
        if gen != sess.generation:
            return
        if ci < sess.idx:          # 이미 재생된 청크는 건너뛴다
            ci = sess.idx
            continue
        if sess.ahead() > _AHEAD_SEC or len(sess.cache) >= _MAX_CHUNKS:
            await asyncio.sleep(0.2)
            continue
        if ci not in sess.cache and ci not in sess.inflight:
            await _synth_chunk(sess, ci, gen)
        ci += 1


async def _emit_timed(sess, ci: int, dur: float, gen: int, lead: float = 0.0):
    """정본 _emit_timed — 청크가 '재생되는 동안' 문장 하이라이트를 시간 비례로 넘긴다.

    lead: 이 청크가 로봇 앞 큐에서 실제로 재생되기까지 남은 시간(초).
          큐에 넣은 즉시 하이라이트를 옮기면 소리보다 앞서 달리므로 그만큼 기다린다.
    """
    try:
        c = sess.paras[ci]
        i0, i1 = int(c.get("i0", ci)), int(c.get("i1", ci))
        if lead > 0:
            await asyncio.sleep(lead)
        if gen != sess.generation or sess.paused or sess.conn is None:
            return
        sess.playing_idx = i0
        _save_state_idx(sess.slug, i0)
        idxs = list(range(i0, i1 + 1))
        if len(idxs) < 2 or dur <= 0:
            return
        total = float(sum(max(1, len(sess.sents[k].get("text") or "")) for k in idxs))
        for pos in range(1, len(idxs)):
            prev = max(1, len(sess.sents[idxs[pos - 1]].get("text") or ""))
            await asyncio.sleep(dur * prev / total)
            if gen != sess.generation or sess.paused or sess.conn is None:
                return
            sess.playing_idx = idxs[pos]
            _save_state_idx(sess.slug, idxs[pos])
    except Exception:
        pass


def _save_state_idx(slug, idx) -> None:
    if not slug:
        return
    try:
        st = _load_state()
        st[slug] = int(idx)
        _save_state(st)
    except Exception:
        pass


async def _send_chunk(sess, ci: int, is_first: bool) -> float:
    """정본의 '재생'(soundcard) 자리만 로봇 스피커로 바꾼 부분."""
    import numpy as np

    from core.handle.sendAudioHandle import sendAudioMessage
    from core.providers.tts.dto.dto import SentenceType

    conn = sess.conn
    wav, dur = sess.cache.pop(ci, (b"", 0.0))
    text = (sess.paras[ci].get("text") or "").strip()
    if not wav or conn is None:
        return dur
    a, _sr = _reader.read_wav(wav)
    pcm = (np.clip(a, -1.0, 1.0) * 32767.0).astype("int16").tobytes()
    packets = []
    try:
        enc = conn.tts.ensure_encoder()
        enc.encode_pcm_to_opus_stream(pcm, True, lambda p: packets.append(p))
    except Exception as e:
        print("[read_text] opus encode failed: %s" % e, flush=True)
        return dur
    stype = SentenceType.FIRST if is_first else SentenceType.MIDDLE
    # 문서 전체가 같은 sentence_id 여야 sendAudioMessage 가 메시지를 버리지 않는다.
    try:
        conn.sentence_id = _READ_SID
    except Exception:
        pass
    await sendAudioMessage(conn, stype, packets, text, _READ_SID)
    # 전송은 즉시 반환되고 로봇(rate controller)이 60ms/패킷으로 페이싱해 재생한다.
    # 여기서 dur 만큼 기다리면 다음 청크 전송이 늦어져 청크 사이가 끊긴다.
    return dur


async def _run(sess: ReadSession):
    """정본 reader_ui.run 이식 — 미리 합성된 청크를 순서대로 로봇에 보낸다."""
    gen = sess.generation
    n = len(sess.paras)

    # 정본 BUFFER_START_SEC: 재생을 시작하기 전에 오디오를 쌓아둔다
    sess.state = "preparing"
    t0 = time.time()
    while gen == sess.generation and sess.ahead() < _START_SEC:
        if sess.idx + len(sess.cache) >= n or time.time() - t0 > 180:
            break
        await asyncio.sleep(0.2)
    if gen != sess.generation:
        return
    sess.state = "playing"

    first = sess.first_pending
    while sess.idx < n:
        if gen != sess.generation or sess.conn is None:
            return
        if getattr(sess.conn, "client_abort", False):
            # 로봇 화면 터치 등 = 대화가 끼어들었다 → 일시정지하고 위치를 저장한다.
            sess.paused = True
            sess.state = "paused"
            _save_state_idx(sess.slug, sess.playing_idx)
            print("[read_text] abort -> pause idx=%d" % sess.playing_idx, flush=True)
            try:
                sess.conn.client_abort = False
            except Exception:
                pass
            return
        if sess.paused:
            sess.state = "paused"
            await asyncio.sleep(0.3)
            continue

        # 로봇 앞 큐가 _SEND_AHEAD_SEC 를 넘지 않게 기다린다(소리·하이라이트 동기).
        while (gen == sess.generation and not sess.paused
               and _queue_sec(sess.conn) > _SEND_AHEAD_SEC):
            if getattr(sess.conn, "client_abort", False):
                break
            await asyncio.sleep(0.1)
        if gen != sess.generation:
            return
        if sess.paused or getattr(sess.conn, "client_abort", False):
            continue

        ci = sess.idx
        t0 = time.time()
        while ci not in sess.cache:
            if gen != sess.generation:
                return
            if time.time() - t0 > 300:
                print("[read_text] synth timeout ci=%d" % ci, flush=True)
                break
            if ci not in sess.inflight and sess.conn is not None:
                await _synth_chunk(sess, ci, gen)
            else:
                await asyncio.sleep(0.1)

        try:
            c = sess.paras[ci]
            sess.current_text = (c.get("text") or "").strip()
            lead = _queue_sec(sess.conn)
            dur = await _send_chunk(sess, ci, first)
            first = False
            sess.first_pending = False
            sess.idx = ci + 1
            if dur > 0:
                asyncio.create_task(_emit_timed(sess, ci, dur, gen, lead))
        except Exception as e:
            print("[read_text] send failed ci=%d: %s" % (ci, e), flush=True)
            return

    # 문서 끝 → 로봇을 idle로 돌려준다(tts stop)
    sess.state = "done"
    _set_reading(sess.conn, False)
    try:
        from core.handle.sendAudioHandle import send_tts_message

        await send_tts_message(sess.conn, "stop")
        sess.conn.client_is_speaking = False
    except Exception:
        pass
    print("[read_text] finished %s" % os.path.basename(sess.path or ""), flush=True)


def _start(conn, path: str, offset=None) -> dict:
    """동기 진입점 — 실제 시작은 _start_async (start 메시지 전송 때문에 async)."""
    raise RuntimeError("use _start_async")


async def _start_async(conn, path: str, offset=None, speed=None) -> dict:
    sess = _session
    sess.stop_task()
    try:
        # 재생 중이던 문단이 큐에 남아 있으면 비운다(터치 중단과 동일 효과)
        conn.clear_queues()
    except Exception:
        try:
            while not conn.tts.tts_text_queue.empty():
                conn.tts.tts_text_queue.get_nowait()
        except Exception:
            pass
    sents, paras = _load_chunks(path)
    if not paras:
        return {"ok": False, "error": "empty document"}
    slug = _slug(path)
    st = _load_state()
    if offset is None:
        offset = int(st.get(slug, 0) or 0)
    offset = max(0, min(int(offset), len(sents) - 1))   # 문장 인덱스로 통일
    # 해당 문장을 담은 청크부터 시작
    ci = _chunk_index_of(paras, offset)

    sess.conn = conn
    sess.path = path
    sess.slug = slug
    sess.paras = paras
    sess.sents = sents
    sess.idx = ci
    sess.paused = False
    sess.first_pending = True
    sess.playing_idx = offset
    sess.speed = _write_speed(speed) if speed not in (None, "") else _read_speed()

    # ★ sendAudioMessage 는 sentence_id 가 conn.sentence_id 와 다르면 '조용히' 버린다.
    #   낭독은 대화 턴 밖에서 시작하므로 여기서 직접 고정해야 소리가 난다.
    try:
        conn.sentence_id = _READ_SID
    except Exception:
        pass
    # 이전 턴의 abort 플래그가 남아 있으면 시작하자마자 일시정지로 판단한다 → 리셋
    try:
        conn.client_abort = False
    except Exception:
        pass
    # 낭독 중에는 마이크를 무시한다(자기 소리를 주워 새 턴을 여는 것을 막는다)
    _set_reading(conn, True)
    # 낭독은 로봇 스피커 볼륨을 voice 값으로(서버는 원음 송출)
    try:
        from plugins_func.functions.volume_control import apply_volume

        await apply_volume(conn, "voice")
    except Exception:
        pass
    # ★ 로봇을 Speaking 상태로 만들려면 tts start 메시지를 먼저 보내야 한다.
    #   (대화 경로는 send_stt_message 가 보내주지만 낭독은 직접 호출해야 함)
    try:
        from core.handle.sendAudioHandle import send_tts_message

        await send_tts_message(conn, "start")
        conn.client_is_speaking = True
    except Exception as e:
        print("[read_text] start message failed: %s" % e, flush=True)
    gen = sess.generation
    sess.task = asyncio.create_task(_run(sess))
    sess.prod = asyncio.create_task(_producer(sess, gen))
    return {"ok": True, "file": os.path.basename(path), "offset": offset,
            "total": len(sents), "chunks": len(paras), "speed": sess.speed,
            "state": sess.state}


async def _pause_async(conn=None) -> dict:
    """일시정지 = 즉시 정지 + 로봇을 Idle 로 복귀.

    정본은 로컬 스피커라 멈추면 조용해지지만, 로봇은 상태기계라 `tts stop`을
    받아야 Speaking 에서 Idle 로 돌아간다(안 보내면 마지막 자막·스피커 표시·
    LED 가 그대로 남아 갇힌다). 재개는 `_resume_async` 가 start 를 다시 보낸다.
    """
    out = _pause()
    c = conn or _session.conn
    if c is not None:
        _set_reading(c, False)      # 로봇이 idle 이므로 마이크는 다시 연다
        try:
            from core.handle.sendAudioHandle import send_tts_message

            await send_tts_message(c, "stop")
            c.clearSpeakStatus()
            c.client_is_speaking = False
        except Exception as e:
            print("[read_text] pause stop failed: %s" % e, flush=True)
    return out


def _pause() -> dict:
    """정본의 일시정지 — 소리를 즉시 멈추고 '재생 중이던 문장'을 기억한다."""
    sess = _session
    sess.paused = True
    sess.state = "paused"
    sess.stop_task()
    # 로봇 앞 큐에 남은 소리를 즉시 끊는다(정본은 로컬 버퍼가 비면 바로 조용해진다)
    try:
        sess.conn.clear_queues()
    except Exception:
        pass
    _save_state_idx(sess.slug, sess.playing_idx)
    return {"ok": True, "paused": True, "idx": sess.playing_idx,
            "file": os.path.basename(sess.path or ""), "state": sess.state}


async def _resume_async() -> dict:
    """재개 — 재생 중이던 문장을 담은 청크로 되감아 그 문장부터 다시 보낸다."""
    sess = _session
    if not sess.path or sess.conn is None:
        return {"ok": False, "error": "nothing to resume"}
    sess.idx = _chunk_index_of(sess.paras, sess.playing_idx)
    sess.paused = False
    sess.first_pending = True
    try:
        sess.conn.client_abort = False
        sess.conn.clear_queues()      # 일시정지 중에 열린 대화 턴의 오디오를 걷어낸다
        sess.conn.sentence_id = _READ_SID
    except Exception:
        pass
    _set_reading(sess.conn, True)
    try:
        from core.handle.sendAudioHandle import send_tts_message

        await send_tts_message(sess.conn, "start")
        sess.conn.client_is_speaking = True
    except Exception:
        pass
    sess.stop_task()          # 남은 태스크 정리(generation 증가)
    gen = sess.generation
    sess.state = "preparing"
    sess.task = asyncio.create_task(_run(sess))
    sess.prod = asyncio.create_task(_producer(sess, gen))
    return {"ok": True, "idx": sess.playing_idx, "state": sess.state}


def _set_speed(v) -> dict:
    """속도 변경 — 다음 청크부터 적용(정본과 동일). 캐시는 버린다."""
    sess = _session
    sess.speed = _write_speed(v)
    if sess.cache:
        sess.cache.clear()
    return {"ok": True, "speed": sess.speed}


async def _stop_async(conn=None) -> dict:
    """즉시 정지 — abortHandle 과 동일하게 큐(텍스트+오디오)를 비우고 tts stop 을 보낸다.

    (큐만 비우면 로봇의 디코드 버퍼에 남은 몇 문장이 계속 재생된다)
    """
    sess = _session
    sess.stop_task()
    sess.paused = False
    sess.state = "idle"
    _save_state_idx(sess.slug, sess.playing_idx)
    out = {"ok": True, "idx": sess.playing_idx, "file": os.path.basename(sess.path or ""),
           "state": sess.state}
    c = conn or sess.conn
    if c is not None:
        _set_reading(c, False)
        try:
            c.client_abort = True
            c.clear_queues()
        except Exception:
            pass
        try:
            from core.handle.sendAudioHandle import send_tts_message

            await send_tts_message(c, "stop")
            c.clearSpeakStatus()
        except Exception:
            pass
        try:
            c.client_abort = False
        except Exception:
            pass
    return out


def _stop() -> dict:
    """(호환용) 동기 정지 — 큐만 비운다."""
    sess = _session
    sess.stop_task()
    sess.paused = False
    sess.state = "idle"
    if sess.conn is not None:
        _set_reading(sess.conn, False)
    return {"ok": True, "idx": sess.playing_idx, "file": os.path.basename(sess.path or ""),
            "state": sess.state}


def status() -> dict:
    sess = _session
    return {
        "ok": True,
        "state": sess.state,
        "playing": sess.state in ("preparing", "playing") and sess.task is not None,
        "paused": sess.state == "paused",
        "file": os.path.basename(sess.path) if sess.path else "",
        "idx": sess.playing_idx,
        "enqueued": sess.idx,
        "total": len(sess.sents) if sess.sents else len(sess.paras),
        "chunks": len(sess.paras),
        "buffered": round(sess.ahead(), 1),
        "start_sec": _START_SEC,
        "speed": sess.speed,
        "current_text": sess.current_text,
    }


# ---------------------------------------------------------------- HTTP

async def handle_control(request):
    """POST /reader/control — 트레이 앱 낭독 창에서 호출."""
    from aiohttp import web

    try:
        body = await request.json()
    except Exception:
        body = {}
    action = (body.get("action") or "").lower()
    sess = _session
    if action == "status":
        return web.json_response(status())
    if action == "play":
        # WS 는 끊기지 않았는데 stop 이후 sess.conn 을 비워두면 재생이 안 되던 문제 →
        # 마지막 연결을 계속 재사용한다.
        conn = sess.conn or _last_conn
        if conn is None:
            return web.json_response({"ok": False, "error": "no device session (로봇이 연결돼 있어야 해요)"})
        sess.conn = conn
        path = body.get("file") or ""
        if path and not os.path.isabs(path):
            path = os.path.join(READ_DIR, path)
        if not path or not os.path.exists(path):
            files = _list_files()
            if not files:
                return web.json_response({"ok": False, "error": "no document"})
            path = files[0]
        try:
            return web.json_response(await _start_async(
                conn, path, body.get("offset"), body.get("speed")))
        except Exception as e:
            print("[read_text] play error: %s\n%s" % (e, traceback.format_exc()), flush=True)
            return web.json_response({"ok": False, "error": str(e)})
    if action == "pause":
        return web.json_response(await _pause_async())
    if action == "resume":
        return web.json_response(await _resume_async())
    if action == "speed":
        return web.json_response(_set_speed(body.get("speed") or 1.0))
    if action == "stop":
        return web.json_response(await _stop_async())
    # 2026-12-12: 낭독창의 "빼기"가 화면만 지우고 파일이 남던 문제.
    # 파일을 read\_trash\ 로 옮기고 이어읽기 상태도 지운다(복구는 폴더에서 직접).
    if action == "delete":
        name = (body.get("file") or body.get("name") or "").strip()
        if not name:
            return web.json_response({"ok": False, "error": "no file"})
        path = name if os.path.isabs(name) else os.path.join(READ_DIR, name)
        if not os.path.isfile(path):
            return web.json_response({"ok": False, "error": "not found: %s" % os.path.basename(name)})
        slug = _slug(path)
        trash = os.path.join(READ_DIR, "_trash")
        try:
            os.makedirs(trash, exist_ok=True)
            stem, ext = os.path.splitext(os.path.basename(path))
            dst = os.path.join(trash, "%s_%s%s" % (stem, time.strftime("%H%M%S"), ext))
            shutil.move(path, dst)
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)})
        try:
            st = _load_state()
            if slug in st:
                st.pop(slug, None)
                _save_state(st)
        except Exception:
            pass
        return web.json_response({"ok": True, "moved": os.path.basename(dst)})
    if action == "list":
        files = _list_files()
        out = []
        st = _load_state()
        for p in files:
            slug = _slug(p)
            n_sent = 0
            try:
                n_sent = len(_load_chunks(p)[0])
            except Exception:
                n_sent = 0
            out.append(
                {
                    "name": os.path.basename(p),
                    "slug": slug,
                    "paragraphs": n_sent,
                    "idx": int(st.get(slug, 0) or 0),
                }
            )
        return web.json_response({"ok": True, "files": out})
    if action == "preview":
        name = body.get("file") or ""
        p = os.path.join(READ_DIR, name) if name and not os.path.isabs(name) else name
        if not p or not os.path.exists(p):
            return web.json_response({"ok": False, "error": "no such file"})
        try:
            sents, _chunks = _load_chunks(p)
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)})
        st = _load_state()
        slug = _slug(p)
        idx = int(st.get(slug, 0) or 0)
        # 화면 본문 = 문장 목록. 트레이 앱은 본문을 \n\n 로 잘라 오프셋을 만들므로
        # 문장 단위로 내려야 하이라이트가 음성과 정확히 맞는다.
        head = "\n\n".join((s.get("text") or "") for s in sents[:8000])
        return web.json_response(
            {
                "ok": True,
                "name": os.path.basename(p),
                "paragraphs": len(sents),
                "chunks": len(_chunks),
                "idx": idx,
                "speed": _read_speed(),
                "text": head,
            }
        )
    return web.json_response({"ok": False, "error": "unknown action: %s" % action})


def register_conn(conn) -> None:
    global _last_conn
    _last_conn = conn
    _session.conn = conn


def unregister_conn(conn) -> None:
    _set_reading(conn, False)
    if _session.conn is conn:
        _pause()


# ---------------------------------------------------------------- voice tool

read_text_function_desc = {
    "type": "function",
    "function": {
        "name": "read_text",
        "description": "문서 낭독을 시작하거나 멈춘다. 사용자가 '읽어줘'라고 하면 start.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "pause", "stop"], "description": "start=이어서 낭독, pause=일시정지, stop=정지"},
                "file": {"type": "string", "description": "읽을 파일 이름(선택)"},
            },
        },
    },
}


@register_function("read_text", read_text_function_desc, ToolType.SYSTEM_CTL)
async def read_text(conn, action: str = "start", file: str = ""):
    try:
        if action == "pause":
            _pause()
            return ActionResponse(action=Action.RESPONSE, result="paused", response="낭독을 잠깐 멈췄어.")
        if action == "stop":
            await _stop_async(conn)
            return ActionResponse(action=Action.RESPONSE, result="stopped", response="낭독을 그만둘게.")
        path = ""
        if file:
            cand = os.path.join(READ_DIR, file)
            if os.path.exists(cand):
                path = cand
        if not path:
            files = _list_files()
            if not files:
                return ActionResponse(action=Action.RESPONSE, result="no-document", response="읽을 문서가 없어. 낭독 창에 파일을 넣어줘.")
            path = files[-1]
        info = await _start_async(conn, path)
        if not info.get("ok"):
            return ActionResponse(action=Action.RESPONSE, result=info.get("error", "fail"), response="지금은 읽을 수가 없어.")
        return ActionResponse(action=Action.RECORD, result="reading", response="")
    except Exception as e:
        print("[read_text] error: %s\n%s" % (e, traceback.format_exc()), flush=True)
        return ActionResponse(action=Action.RESPONSE, result=str(e), response="낭독을 시작하지 못했어.")
