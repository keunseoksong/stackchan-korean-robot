#!/usr/bin/env python3
"""StackChan 브리지 런처 — 원본 소스 유실(.pyc만 존재) 대응 + 숙소 LAN 직결.

원본: /home/<USER>/.hermes/scripts/stackchan_bridge.py
      → __pycache__/stackchan_bridge.cpython-311.pyc 로드

패치:
  - LISTEN_HOST 0.0.0.0, websocket.url ws://<LAN_BC250>:8781/stackchan/v1/  (LAN 직결)
  - DEVICE_FW_VERSION 0.0.1 (기기 0.0.2보다 낮게 → 업데이트 루프 방지)
  - OTA 라우트 변형 대응 (루트 / POST 포함)
  - STT → 2080ti VoiceServer 8792 (faster-whisper CUDA)
  - LLM → 8778 브리지 **SSE 스트리밍**: 문장이 완성되는 즉시 TTS 큐로
  - TTS → 2080ti VoiceServer 8791 스트림: 도착 청크 즉시 16k 리샘플 → Opus 전송
  - VAD 임계 상향 + 최소 발화 600ms + 2자 미만 STT 무시 (자기 목소리 헛턴 억제)
"""
import asyncio
import importlib.util
import os
import re
import time

import aiohttp

PYC = "/home/<USER>/.hermes/scripts/__pycache__/stackchan_bridge.cpython-311.pyc"

spec = importlib.util.spec_from_file_location("stackchan_bridge", PYC)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

m.LISTEN_HOST = os.environ.get("STACKCHAN_LISTEN_HOST", "0.0.0.0")


def _local_ip():
    """로봇이 접속할 이 박스의 LAN IP를 자동 감지(IP가 바뀌어도 URL이 따라간다)."""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("<LAN_GW>", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


LAN_IP = os.environ.get("STACKCHAN_LAN_IP") or _local_ip()
VOICE_HOST = os.environ.get("STACKCHAN_VOICE_HOST", "<LAN_GPU>")
m.KOBOLD_BASE = os.environ.get("STACKCHAN_STT", f"http://{VOICE_HOST}:8792")
LLM_BASE = os.environ.get("STACKCHAN_LLM", "http://<BC250>:8778")
WS_URL = os.environ.get("STACKCHAN_WS_URL") or f"ws://{LAN_IP}:8781/stackchan/v1/"
# 기기(0.0.2)보다 낮아야 '새 버전' 판정이 안 나고 업데이트 루프로 안 빠진다
m.DEVICE_FW_VERSION = os.environ.get("STACKCHAN_FW_VERSION", "0.0.1")
TTS_STREAM_URL = os.environ.get(
    "STACKCHAN_TTS_URL") or f"http://{VOICE_HOST}:8791/v1/audio/speech_stream"
TTS_VOICE = os.environ.get("STACKCHAN_TTS_VOICE", "sohee")
MUSIC_DEVICE = os.environ.get("STACKCHAN_MUSIC_DEVICE", "stackchan")
_MUSIC_TASK = None   # 재생 중인 음악 태스크(새 턴이 오면 취소)
LLM_MAX_TOKENS = int(os.environ.get("STACKCHAN_LLM_MAX_TOKENS", "400"))
# 로컬 LLM(8778)의 시스템 프롬프트를 그대로 쓴다 — '짧게 답해' 힌트는 넣지 않는다
SHORT_HINT = os.environ.get("STACKCHAN_SHORT_HINT", "0") == "1"
# 재생 시작 전 미리 쌓는 버퍼(500ms 단위 개수). 10 = 5초
INITIAL_BUFFER_ITEMS = int(os.environ.get("STACKCHAN_PREBUF", "10"))

# VAD 원복(초기 pyc 값): 아까 잘 되던 상태로
m.VAD_RMS = float(os.environ.get("STACKCHAN_VAD_RMS", "0.012"))
m.VAD_MIN_SPEECH_MS = int(os.environ.get("STACKCHAN_VAD_MIN_MS", "300"))
m.VAD_SILENCE_MS = int(os.environ.get("STACKCHAN_VAD_SILENCE_MS", "1200"))
# 턴 종료 후 이 시간 동안은 busy 유지(재생 꼬리·주변 소리로 즉시 다음 턴 방지)
TURN_COOLDOWN_S = float(os.environ.get("STACKCHAN_COOLDOWN", "1.2"))

_orig_payload = m.ota_payload


def ota_payload(device_id=None):
    d = _orig_payload(device_id)
    d["websocket"]["url"] = WS_URL
    return d


m.ota_payload = ota_payload

# ---- WS 인스턴스 추적 + 볼륨 제어 (MCP tools/call) ----
# pyc 내부 클로저에 갇힌 ws 객체를 얻기 위해 WebSocketResponse 생성자를 감싼다.
_TRACKED = []
_orig_ws_cls = m.web.WebSocketResponse


class _TrackedWS(_orig_ws_cls):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        _TRACKED.append(self)

    async def send_str(self, data, compress=None):
        # 서버 hello의 audio_params.sample_rate를 실제 스트림(24kHz)과 일치시킨다.
        #  16k로 선언하면 로봇이 "16000 → 24000" 리샘플 경로를 타서 음악 장시간 재생 시
        #  오디오 파이프라인이 죽는다(WS 종료, 로봇은 살아있음).
        try:
            if isinstance(data, str) and '"hello"' in data and "audio_params" in data:
                import json as _j
                obj = _j.loads(data)
                if obj.get("type") == "hello":
                    ap = obj.setdefault("audio_params", {})
                    ap["sample_rate"] = 24000
                    data = _j.dumps(obj, ensure_ascii=False)
        except Exception:
            pass
        if compress is None:
            return await super().send_str(data)
        return await super().send_str(data, compress)

    async def close(self, *a, **k):
        try:
            _TRACKED.remove(self)
        except ValueError:
            pass
        return await super().close(*a, **k)


m.web.WebSocketResponse = _TrackedWS

VOLUME = int(os.environ.get("STACKCHAN_VOLUME", "80"))


async def _volume_task():
    """새 WS 세션이 열리면 2초 뒤 볼륨을 설정한다."""
    import json as _j
    seen = set()
    while True:
        await asyncio.sleep(2)
        for ws in list(_TRACKED):
            if ws in seen or ws.closed:
                continue
            seen.add(ws)
            try:
                await ws.send_str(_j.dumps({
                    "type": "mcp",
                    "payload": {
                        "jsonrpc": "2.0",
                        "id": 9001,
                        "method": "tools/call",
                        "params": {
                            "name": "self.audio_speaker.set_volume",
                            "arguments": {"volume": VOLUME},
                        },
                    },
                }, ensure_ascii=False))
                m.log.info("[mcp] set_volume %d 전송", VOLUME)
            except Exception as e:
                m.log.warning("[mcp] set_volume 실패 %s", e)
        seen = {w for w in seen if not w.closed}


def _make_encoder(bit_rate=24000):
    """Opus 출력을 24kHz로 맞춘다.

    원본 pyc 인코더는 16k 입력을 48kHz로 업샘플해 48k Opus를 만든다. 그러면
    로봇(ESP32, 240MHz)이 매 프레임 48k 디코드 + 24k 리샘플을 해야 해서
    왜곡·크래시가 난다. 다운링크 24kHz는 공식 문서가 권장하는 값이기도 하다.
    bit_rate: TTS 기본 24kbps, 음악은 16kbps로 낮춰 대역폭을 줄인다.
    """
    import numpy as _np

    def _up24(self, pcm16k):
        arr = _np.frombuffer(pcm16k, dtype=_np.int16)
        if arr.size == 0:
            return b""
        n_out = int(arr.size * 24000 // 16000)
        idx = _np.arange(n_out) * (16000.0 / 24000.0)
        out = _np.interp(idx, _np.arange(arr.size), arr.astype(_np.float32))
        return out.astype(_np.int16).tobytes()

    cls = type("Enc24k", (m.OpusEncoder,), {"OUT_RATE": 24000, "_upsample": _up24})
    e = cls()
    try:
        # PyAV는 첫 encode 전에만 속성 변경이 유효하다
        e.ctx.bit_rate = bit_rate
    except Exception:
        pass
    return e


async def _maybe_await(v):
    if hasattr(v, "__await__"):
        return await v
    return v


_SENT_END = re.compile(r"(?<=[.!?。？！…])\s*")
# whisper 무음 환청(소리 없는데 만들어내는 문구) 차단
HALLU_FRAGMENTS = (
    "시청해 주셔서", "시청해주셔서", "감사합니다", "구독", "좋아요를 눌러",
    "다음 영상", "MBC", "KBS", "SBS", "자막", "번역", "편집", "제작",
    "구독과 좋아요", "알림 설정",
)


def _is_hallucination(text):
    t = (text or "").strip()
    if not t:
        return True
    core = re.sub(r"[^0-9A-Za-z가-힣]", "", t)
    if len(core) <= 2:
        return True
    if len(core) <= 18:
        for frag in HALLU_FRAGMENTS:
            if frag in t:
                return True
    return False


def _split_first_sentence(buf):
    """buf에서 첫 문장을 꺼낸다. 없으면 (None, buf)."""
    mt = _SENT_END.search(buf)
    if not mt:
        return None, buf
    idx = mt.end()
    sent = buf[:idx].strip()
    rest = buf[idx:]
    if not sent:
        return None, rest
    return sent, rest


def _split_long(sent, limit=40):
    """긴 문장을 쉼표에서 잘라 첫 TTS 합성 시간을 줄인다."""
    if len(sent) <= limit:
        return [sent]
    parts = []
    cur = ""
    for seg in re.split(r"(?<=[,，])\s*", sent):
        if not seg:
            continue
        if cur and len(cur) + len(seg) > limit:
            parts.append(cur.strip())
            cur = seg
        else:
            cur += seg
    if cur.strip():
        parts.append(cur.strip())
    # '.' 같은 파편은 앞 조각에 붙인다 (TTS 204 남발 → 갭)
    merged = []
    for p in parts:
        if merged and len(p) < 6:
            merged[-1] = merged[-1] + p
        else:
            merged.append(p)
    # 맨 앞이 파편이면 다음 조각에 붙인다
    out = []
    for x in merged:
        if out and len(x) < 2:
            out[-1] = out[-1] + x
        else:
            out.append(x)
    if len(out) >= 2 and len(out[0]) < 2:
        out[1] = out[0] + out[1]
        out = out[1:]
    return [x.strip() for x in out if x.strip() and len(x.strip()) >= 2]


async def _llm_stream(sess, user_text, q, log, on_first=None):
    """8778 SSE 스트리밍 → 문장 완성 즉시 q로. 반환: 전체 텍스트.
    on_first(문장): 첫 문장이 완성되는 즉시 호출(xiaozhi 순서: llm → tts start)."""
    if SHORT_HINT:
        user_text = user_text + "\n\n(두세 문장으로 짧게 답해줘)"
    payload = {
        "model": "gemma4",
        "messages": [{"role": "user", "content": user_text}],
        "stream": True,
        "temperature": 0.8,
        "max_tokens": LLM_MAX_TOKENS,
    }
    import json as _j
    full = []
    buf = ""
    async with sess.post(
        LLM_BASE + "/v1/chat/completions",
        json=payload,
        headers={"X-Device": MUSIC_DEVICE},
        timeout=aiohttp.ClientTimeout(total=180),
    ) as resp:
        if resp.status != 200:
            body = await resp.text()
            log.warning("[llm] HTTP %s: %s", resp.status, body[:120])
            await q.put(None)
            return "".join(full)
        async for raw in resp.content:
            line = raw.strip()
            if not line.startswith(b"data: "):
                continue
            data = line[6:]
            if data == b"[DONE]":
                break
            try:
                obj = _j.loads(data.decode("utf-8", "replace"))
                delta = (obj.get("choices") or [{}])[0].get("delta") or {}
                piece = delta.get("content") or ""
            except Exception:
                continue
            if not piece:
                continue
            full.append(piece)
            buf += piece
            while True:
                sent, buf = _split_first_sentence(buf)
                if sent is None:
                    break
                for piece2 in _split_long(sent):
                    if on_first is not None:
                        await on_first(piece2)
                    await q.put(piece2)
    tail = buf.strip()
    if tail:
        for piece2 in _split_long(tail):
            if on_first is not None:
                await on_first(piece2)
            await q.put(piece2)
    await q.put(None)
    return "".join(full)


async def _tts_fetch(sess, q_sent, q_pcm, log):
    """문장 → 8791 스트림 → (sr, 24k PCM 500ms 덩어리)를 q_pcm에.
    plain(문장 통째)은 첫 소리가 8~10초 늦고 생성을 전송과 겹칠 수 없어 더 나빴다.
    스트림 + 별도 fetch 태스크로 '생성이 전송보다 앞서게' 유지한다."""
    while True:
        sentence = await q_sent.get()
        if sentence is None:
            await q_pcm.put(None)
            return
        try:
            # 문장 시작 아티팩트 방지: 60ms 무음 프리롤(24k)
            await q_pcm.put((24000, b"\x00" * (int(24000 * 0.06) * 2)))
            async with sess.post(
                TTS_STREAM_URL,
                json={"input": sentence, "voice": TTS_VOICE, "stream": True},
                timeout=aiohttp.ClientTimeout(total=180),
            ) as resp:
                if resp.status != 200:
                    log.info("[tts] skip HTTP %s (%s)", resp.status, sentence[:16])
                    continue
                sr = int(resp.headers.get("X-Sample-Rate") or 24000)
                buf = bytearray()
                unit = int(sr * 0.5) * 2
                async for chunk in resp.content.iter_any():
                    if not chunk:
                        continue
                    buf += chunk
                    while len(buf) >= unit:
                        await q_pcm.put((sr, bytes(buf[:unit])))
                        del buf[:unit]
                if buf:
                    await q_pcm.put((sr, bytes(buf)))
        except Exception as e:
            log.warning("[tts] 스트림 실패 %s: %s", type(e).__name__, e)


async def _music_play(send_bytes, enc, log, since_ts):
    """이번 턴에서 새로 시작된 곡을 로봇 스피커로 스트리밍(16k PCM → Opus).
    자체 세션·자체 인코더를 소유해 백그라운드 태스크로 돌 수 있다.
    (턴 끝 enc.flush() 이후 같은 인코더를 쓰면 PyAV EOF가 난다)"""
    enc = _make_encoder()   # 24kbps(16kbps는 스트림 중단·부하 문제로 기각, 2026-12-09)
    async with aiohttp.ClientSession() as sess:
        return await _music_play_inner(sess, send_bytes, enc, log, since_ts)


async def _music_play_inner(sess, send_bytes, enc, log, since_ts):
    try:
        async with sess.get(
            f"{LLM_BASE}/music/now?device={MUSIC_DEVICE}",
            headers={"X-Device": MUSIC_DEVICE},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as r:
            now = await r.json()
    except Exception as e:
        log.info("[music] now 조회 실패 %s", e)
        return None
    if not now.get("playing"):
        return None
    try:
        started = float(now.get("started") or 0)
    except Exception:
        started = 0.0
    if started < since_ts - 2:
        return None  # 이미 돌던 곡(폰 재생 등)은 건드리지 않는다
    mid = now.get("id")
    log.info("[music] 재생 시작 id=%s %r", mid, now.get("title"))
    try:
        async with sess.get(
            f"{LLM_BASE}/music/stream_pcm/{mid}?device={MUSIC_DEVICE}",
            headers={"X-Device": MUSIC_DEVICE},
            timeout=aiohttp.ClientTimeout(total=1800),
        ) as r:
            if r.status != 200:
                log.info("[music] stream HTTP %s", r.status)
                return mid
            sr = int(r.headers.get("X-Sample-Rate") or 16000)
            buf = bytearray()
            unit = int(sr * 0.5) * 2
            # 음악 스트림은 실시간보다 훨씬 빨리 도착한다 — 60ms 페이싱 없이 밀어넣으면
            # 로봇 수신 버퍼가 넘쳐 몇 초 간격으로 끊긴다.
            next_send = 0.0
            async for chunk in r.content.iter_any():
                buf += chunk
                while len(buf) >= unit:
                    # 500ms 블록을 프레임 길이와 무관하게 정확히 0.5초에 걸쳐 보낸다
                    # (프레임 수×60ms로 계산하면 인코더 프레임 길이가 다를 때 재생 속도가 틀어진다)
                    pkts = enc.encode(m.resample_to_16k(bytes(buf[:unit]), sr))
                    step = 0.5 / max(len(pkts), 1)
                    for pkt in pkts:
                        now = time.monotonic()
                        if next_send < now:
                            next_send = now
                        delay = next_send - now
                        if delay > 0:
                            await asyncio.sleep(delay)
                        next_send += step
                        await _maybe_await(send_bytes(pkt))
                    del buf[:unit]
            if buf:
                for pkt in enc.encode(m.resample_to_16k(bytes(buf), sr)):
                    await _maybe_await(send_bytes(pkt))
    except Exception as e:
        log.info("[music] 스트림 종료 %s: %s", type(e).__name__, e)
    return mid


async def handle_pcm_turn(send_json, send_bytes, pcm):
    import time

    async def js(obj):
        await _maybe_await(send_json(obj))

    async def bs(pkt):
        await _maybe_await(send_bytes(pkt))

    t0 = time.time()
    m.log.info("[turn] 시작 pcm=%.2fs", len(pcm) / 2.0 / 16000.0)
    music_pending = False
    # 무음/저레벨 오디오는 STT 자체를 부르지 않는다(환청 원천 차단)
    try:
        import numpy as _np
        _a = _np.frombuffer(pcm, dtype=_np.int16)
        if _a.size == 0:
            m.log.info("[turn] 빈 오디오 — 무시")
            return
        _rms = float(_np.sqrt(_np.mean((_a.astype(_np.float32) / 32768.0) ** 2)))
        if _rms < 0.006:
            m.log.info("[turn] 오디오 RMS 낮음(%.4f) — 무시", _rms)
            return
    except Exception:
        pass
    # 진단용 WAV 저장(STACKCHAN_SAVE_WAV=1)
    if os.environ.get("STACKCHAN_SAVE_WAV") == "1":
        try:
            import wave as _wave
            _p = f"/home/<USER>/.hermes/cache/scratch/turn_{int(time.time())}.wav"
            with _wave.open(_p, "wb") as _w:
                _w.setnchannels(1)
                _w.setsampwidth(2)
                _w.setframerate(16000)
                _w.writeframes(pcm)
            m.log.info("[turn] WAV %s", _p)
        except Exception:
            pass
    try:
        text = await m.transcribe(pcm)
    except Exception as e:
        m.log.warning("[turn] STT 실패 %s: %s", type(e).__name__, e)
        return
    text = (text or "").strip()
    if _is_hallucination(text):
        m.log.info("[turn] STT 무시(환청/짧음) %r", text)
        return
    await js({"type": "stt", "text": text})
    t_stt = time.time()
    m.log.info("[turn] STT %.1fs: %r", t_stt - t0, text)

    enc = _make_encoder()
    first_audio = [None]
    pkt_count = [0]

    async def save_pcm(pcm16k):
        for pkt in enc.encode(pcm16k):
            if first_audio[0] is None:
                first_audio[0] = time.time() - t0
            await bs(pkt)
            pkt_count[0] += 1

    # xiaozhi 순서: llm → tts start → sentence_start… → stop
    q_sent = asyncio.Queue()
    q_pcm = asyncio.Queue()
    first_done = [False]

    async def on_first(sentence):
        if first_done[0]:
            return
        first_done[0] = True
        await js({"type": "llm", "emotion": m.guess_emotion(sentence), "text": sentence})

    async def producer(sess):
        try:
            reply = await _llm_stream(sess, text, q_sent, m.log, on_first=on_first)
            await q_sent.put(None)
            return reply
        except Exception as e:
            m.log.warning("[turn] LLM 실패 %s: %s", type(e).__name__, e)
            await q_sent.put(None)
            return ""

    async def fetcher(sess):
        await _tts_fetch(sess, q_sent, q_pcm, m.log)

    async def transmitter():
        # 초기 버퍼(프리버퍼)를 쌓은 뒤 재생 시작.
        pre = []
        started = False
        # 프레임 페이싱: 60ms 오디오를 60ms 간격으로 보낸다.
        #  500ms를 한꺼번에 밀어넣으면 로봇 수신 버퍼가 넘쳐 재생이 잘리거나 리부트한다
        #  (xiaozhi-esp32 issue #3349: 초기 Opus 버스트 → 재생 cutoff).
        FRAME_S = float(os.environ.get("STACKCHAN_PACE_MS", "60")) / 1000.0
        next_send = 0.0

        async def send_item(item):
            nonlocal next_send
            sr, data = item
            pkts = enc.encode(m.resample_to_16k(data, sr))
            if first_audio[0] is None and pkts:
                first_audio[0] = time.time() - t0
            # 블록 지속시간 기반 페이싱: 이 블록의 실제 오디오 길이만큼 걸쳐 보낸다.
            #  (프레임 수×60ms 같은 고정값은 프레임 길이 가정이 틀리면 속도가 무너진다)
            step = (len(data) / 2.0 / sr) / max(len(pkts), 1)
            for pkt in pkts:
                if FRAME_S > 0:
                    now = time.monotonic()
                    if next_send < now:
                        next_send = now
                    delay = next_send - now
                    if delay > 0:
                        await asyncio.sleep(delay)
                    next_send += step
                await bs(pkt)
                pkt_count[0] += 1
        while True:
            item = await q_pcm.get()
            if item is None:
                if not started and pre:
                    await js({"type": "tts", "state": "start"})
                    started = True
                for it in pre:
                    await send_item(it)
                return
            if not started:
                pre.append(item)
                if len(pre) >= INITIAL_BUFFER_ITEMS:
                    started = True
                    # tts start는 실제 오디오를 보내는 순간 함께 보낸다
                    # (start 후 침묵이 길면 로봇이 말 시작을 포기해 앞 문장을 건너뛴다)
                    await js({"type": "tts", "state": "start"})
                    for it in pre:
                        await send_item(it)
                    pre.clear()
                continue
            await send_item(item)

    async with aiohttp.ClientSession() as sess:
        tasks = [
            asyncio.create_task(producer(sess)),
            asyncio.create_task(fetcher(sess)),
            asyncio.create_task(transmitter()),
        ]
        reply = await tasks[0]
        await tasks[2]
        await tasks[1]
        # 음악: 이번 턴에서 새로 시작된 곡이면 별도 태스크로 재생(새 턴이 오면 취소된다)
        #  tts stop은 음악 태스크가 끝날 때 보낸다 — 먼저 보내면 로봇이 idle로 가서
        #  음악 오디오 프레임을 전부 버린다(문서: listening/idle 상태 프레임 드롭).
        async def _music_wrap():
            try:
                await _music_play(send_bytes, None, m.log, t0)
            finally:
                # 전이 보호: 로봇이 오디오 큐를 소진할 시간을 준 뒤 stop을 보낸다.
                try:
                    await asyncio.sleep(0.6)
                except Exception:
                    pass
                try:
                    await js({"type": "tts", "state": "stop"})
                except Exception:
                    pass
        asyncio.create_task(_music_wrap())
        music_pending = True

    for pkt in enc.flush():
        await bs(pkt)
        pkt_count[0] += 1
    if not music_pending:
        await js({"type": "tts", "state": "stop"})
    if reply:
        m.log.info("[llm] %s", reply[:120])
    m.log.info("[turn] 완료 %.1fs (첫 오디오 %s, opus %d)",
               time.time() - t0,
               ("%.1fs" % first_audio[0]) if first_audio[0] else "-",
               pkt_count[0])
    # busy 유지: 재생 꼬리와 주변 소리로 즉시 다음 턴이 열리는 것을 막는다
    if TURN_COOLDOWN_S > 0:
        await asyncio.sleep(TURN_COOLDOWN_S)


m.handle_pcm_turn = handle_pcm_turn

m.log.info("[launcher] listen %s:%s", m.LISTEN_HOST, m.LISTEN_PORT)
m.log.info("[launcher] ws url -> %s", WS_URL)
m.log.info("[launcher] STT -> %s", m.KOBOLD_BASE)
m.log.info("[launcher] LLM -> %s (stream, max_tokens=%d, hint=%s)",
           LLM_BASE, LLM_MAX_TOKENS, SHORT_HINT)
m.log.info("[launcher] TTS -> %s (voice=%s, stream)", TTS_STREAM_URL, TTS_VOICE)
m.log.info("[launcher] VAD rms=%.3f min_speech=%dms", m.VAD_RMS, m.VAD_MIN_SPEECH_MS)

app = m.build_app()


async def _start_volume_task(_app):
    asyncio.create_task(_volume_task())


app.on_startup.append(_start_volume_task)

# OTA 경로 변형 대응: 펌웨어가 ota_url 뒤에 /xiaozhi/ota/ 를 붙이든 안 붙이든 받는다
# (v0.0.2 실측: ota_url 그대로 POST / 로 호출한다 — 405가 나면 WS 주소를 못 받는다)
for _pat in ("/xiaozhi/ota{tail:.*}", "/{pre:.*}/xiaozhi/ota/"):
    try:
        app.router.add_get(_pat, m.handle_ota)
        app.router.add_post(_pat, m.handle_ota)
        m.log.info("[launcher] route %s", _pat)
    except Exception as _e:
        m.log.warning("[launcher] route %s: %s", _pat, _e)
try:
    app.router.add_get("/", m.handle_ota)
    app.router.add_post("/", m.handle_ota)
    m.log.info("[launcher] route / (root OTA)")
except Exception as _e:
    m.log.warning("[launcher] route /: %s", _e)

m.web.run_app(app, host=m.LISTEN_HOST, port=m.LISTEN_PORT, print=None)
