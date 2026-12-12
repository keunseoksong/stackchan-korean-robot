"""play_music (StackChan 전용 개조)

bc-250 브리지(voice_matrix_bridge)의 음악 두뇌를 그대로 쓴다.
- POST http://<BC250>:8778/music/play {"query": "..."}
  → 브리지가 music_lib.pick() 후보 추림 + _llm_pick() LLM 선곡
  → {"ok": true, "id": N, "title": ..., "artist": ..., "url": "/music/stream/N", "line": "..."}
- 브리지 스트림을 받아 임시 파일로 저장하고, TTS 파이프라인의 FILE 타입으로 로봇에 보낸다.
  (서버가 mp3→Opus 인코딩, 로봇은 재생만 — 로봇 스피커에서만 나온다)
"""

import asyncio
import json
import os
import random
import time
import aiohttp
import traceback
from core.providers.tts.dto.dto import TTSMessageDTO, SentenceType, ContentType
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__

BRIDGE_BASE = "http://<BC250>:8778"
MUSIC_CACHE = {}

play_music_function_desc = {
    "type": "function",
    "function": {
        "name": "play_music",
        "description": "当用户要求播放音乐、歌曲时调用。",
        "parameters": {
            "type": "object",
            "properties": {
                "song_name": {
                    "type": "string",
                    "description": "歌曲名称，如果用户没有指定具体歌名则为'random', 明确指定的时返回音乐的名字 示例: ```用户:播放两只老虎\n参数：两只老虎``` ```用户:播放音乐 \n参数：random ```",
                }
            },
            "required": ["song_name"],
        },
    },
}


def _music_cache_dir(conn) -> str:
    base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    path = os.path.join(base, "music_cache")
    os.makedirs(path, exist_ok=True)
    return path


async def _bridge_pick(query: str) -> dict | None:
    timeout = aiohttp.ClientTimeout(total=40)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        # X-Device: stackchan — 브리지가 재생 소유자를 기기별로 구분한다.
        # 없으면 3540 음성비서(desk)가 소유자로 남아 같은 곡을 같이 재생한다(2026-12-10 실측).
        async with session.post(
            f"{BRIDGE_BASE}/music/play",
            json={"query": query, "device": "stackchan"},
            headers={"X-Device": "stackchan"},
        ) as resp:
            data = await resp.json(content_type=None)
    if not isinstance(data, dict) or not data.get("ok"):
        return None
    return data


async def _download(url: str, dest: str) -> int:
    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                return 0
            size = 0
            with open(dest, "wb") as f:
                async for chunk in resp.content.iter_chunked(65536):
                    f.write(chunk)
                    size += len(chunk)
    return size


def _sniff_ext(path: str) -> str:
    """파일 헤더로 실제 컨테이너를 판별한다.

    서버는 AudioSegment.from_file(..., format=확장자)로 포맷을 강제하므로,
    확장자가 실제 내용과 다르면 ffmpeg error 69로 재생이 실패한다.
    bc-250 라이브러리는 m4a/mp3/flac이 섞여 있다.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(16)
    except OSError:
        return ".mp3"
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return ".m4a"
    if head[:4] == b"RIFF":
        return ".wav"
    if head[:4] == b"fLaC":
        return ".flac"
    if head[:4] == b"OggS":
        return ".ogg"
    if head[:3] == b"ID3" or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return ".mp3"
    return ".mp3"


def _fixed_ext(path: str) -> str:
    """확장자를 실제 내용에 맞춰 교정하고 최종 경로를 돌려준다."""
    ext = _sniff_ext(path)
    root, cur = os.path.splitext(path)
    if cur.lower() == ext:
        return path
    new = root + ext
    try:
        os.replace(path, new)
    except OSError:
        return path
    return new


def _enqueue(conn, line: str, path: str | None):
    sid = conn.sentence_id or f"music-{random.randint(1000, 9999)}"
    conn.sentence_id = sid
    conn.tts.store_tts_text(sid, line)
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(sentence_id=sid, sentence_type=SentenceType.FIRST, content_type=ContentType.ACTION)
    )
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=sid,
            sentence_type=SentenceType.MIDDLE,
            content_type=ContentType.TEXT,
            content_detail=line,
        )
    )
    if path:
        conn.tts.tts_text_queue.put(
            TTSMessageDTO(
                sentence_id=sid,
                sentence_type=SentenceType.MIDDLE,
                content_type=ContentType.FILE,
                content_file=path,
            )
        )
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(sentence_id=sid, sentence_type=SentenceType.LAST, content_type=ContentType.ACTION)
    )


def _enqueue_file_only(conn, path: str):
    """곡 소개 없이 파일만 재생(자동 다음 곡)."""
    sid = f"music-{random.randint(100000, 999999)}"
    conn.sentence_id = sid
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(sentence_id=sid, sentence_type=SentenceType.FIRST, content_type=ContentType.ACTION)
    )
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=sid,
            sentence_type=SentenceType.MIDDLE,
            content_type=ContentType.FILE,
            content_file=path,
        )
    )
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(sentence_id=sid, sentence_type=SentenceType.LAST, content_type=ContentType.ACTION)
    )


def _duration_seconds(path: str) -> float:
    try:
        from pydub import AudioSegment

        ext = os.path.splitext(path)[1].lstrip(".").lower() or "mp3"
        audio = AudioSegment.from_file(path, format=ext, parameters=["-nostdin"])
        return float(audio.duration_seconds)
    except Exception:
        return 0.0


# ---------------------------------------------------------------- 머리 춤
# 곡의 BPM(오프라인 분석) 또는 energy 로 템포를 정해 머리를 흔든다. 서버가 곡을 알고
# 있으므로 마이크로 BPM 을 추정하지 않는다. self.neck.set_angles 는 비블로킹이다.
_DANCES: dict = {}          # id(conn) -> asyncio.Task
_DANCE_BPM = {4: 84, 3: 74, 2: 64}
# 2026-12-11 11차: 작은 스텝 랜덤워크. 한 박 이동은 작게(서보 소리↓),
# 여러 박에 걸쳐 쌓여 총 범위는 넓게 움직인다.
_DANCE_YAW_OFFSET = -10     # 정면 보정(실측 확인: 이 값에서 중앙)
_DANCE_HOME = (0, 17)
# 이동 허용 범위(보정 전 좌표)와 한 걸음 크기
_DANCE_YAW_RANGE = (-32, 32)
_DANCE_PITCH_RANGE = (10, 32)
_DANCE_STEP = 6.0           # 한 박 이동량(도) — 서보가 조용한 크기
_DANCE_TURN_KEEP = 0.55     # 가던 방향 유지
_DANCE_TURN_RIGHT = 0.25    # 직각 회전
_DANCE_TURN_BACK = 0.20     # 되돌아가기
_DANCE_STEP_RATIO = 0.30    # 이동시간 = 박자 x 0.30 (작고 빠르게)
_DANCE_START_LEAD = 0.15


async def _neck_move(conn, yaw: int, pitch: int, dur_ms: int) -> None:
    try:
        from core.providers.tools.device_mcp.mcp_handler import call_mcp_tool

        client = getattr(conn, "mcp_client", None)
        if client is None:
            return
        await call_mcp_tool(
            conn,
            client,
            "self_neck_set_angles",
            json.dumps({"yaw": int(yaw), "pitch": int(pitch), "duration_ms": int(dur_ms)}),
            # 5초는 짧았다: 음악 중에는 로봇이 idle 이라 아이들 헤드 wiggle(2~6초 간격)이
            # 같은 서보 뮤텍스를 잡고 있어 set_angles 응답이 늦다(2026-12-12 실측).
            # timeout 을 늘려 경합을 흡수한다. 루프는 절대시각 스케줄이라 드리프트 없음.
            timeout=15,
        )
    except Exception as e:
        try:
            conn.logger.bind(tag=TAG).debug(f"[michel_dance] neck move skipped: {e}")
        except Exception:
            pass


_LED_MODES = ("half", "hue", "pulse")
_led_hue = 0.0


def _hsv_to_rgb(h: float, s: float = 1.0, v: float = 1.0):
    """h: 0~360 → (r,g,b) 0~255."""
    import colorsys

    r, g, b = colorsys.hsv_to_rgb((h % 360.0) / 360.0, s, v)
    return int(r * 255), int(g * 255), int(b * 255)


async def _led_beat(conn, beat_idx: int) -> None:
    """박자마다 LED 링을 바꾼다. 방식(A교대/B색순환/C밝기펄스)은 매번 무작위.

    서버가 곡을 알고 있으므로 LED 는 서버가 정한다(마이크 추정 없음).
    I2C 는 로봇의 LED 워커 태스크가 처리하므로 이 호출은 상태 매핑을 막지 않는다.
    """
    global _led_hue
    try:
        from core.providers.tools.device_mcp.mcp_handler import call_mcp_tool
    except Exception:
        return
    client = getattr(conn, "mcp_client", None)
    if client is None:
        return
    mode = random.choice(_LED_MODES)
    if mode == "half":
        # 짝/홀 박자로 링 절반 교대
        pattern = "half_a" if (beat_idx // 2) % 2 == 0 else "half_b"
        r, g, b = 255, 120, 0
    elif mode == "hue":
        _led_hue = (_led_hue + 60.0) % 360.0
        r, g, b = _hsv_to_rgb(_led_hue)
        pattern = "all"
    else:  # pulse — 같은 색으로 밝기만 교대
        pattern = "all"
        r, g, b = (255, 120, 0) if (beat_idx // 2) % 2 == 0 else (70, 33, 0)
    try:
        await call_mcp_tool(
            conn,
            client,
            "self_led_set",
            json.dumps({"pattern": pattern, "r": r, "g": g, "b": b}),
            # 2026-12-12: 8초는 길었다. 로봇이 응답을 못 하면 그 시간 동안 큐가 쌓여
            # neck 명령까지 밀린다. 짧게 잡아 실패를 빨리 버린다.
            timeout=2,
        )
    except Exception as e:
        try:
            conn.logger.bind(tag=TAG).debug(f"[michel_dance] led skipped: {e}")
        except Exception:
            pass


async def _dance_loop(conn, bpm, max_sec: float, play_at: float = 0.0) -> None:
    """박자 절대시각 기준으로 8패턴을 순환한다(드리프트 없음)."""
    period = 60.0 / max(60.0, min(160.0, float(bpm)))
    if play_at:
        wait = play_at - time.time() - _DANCE_START_LEAD
        if wait > 0:
            try:
                conn.logger.bind(tag=TAG).info(f"[michel_dance] wait {wait:.2f}s for play_at")
            except Exception:
                pass
            await asyncio.sleep(wait)
    t0 = time.time()
    next_t = t0
    i = 0
    last_kind = ""
    # 랜덤워크 상태 — 현재 위치와 진행 방향
    yaw = 0.0
    pitch = float(_DANCE_HOME[1])
    dyaw, dpitch = random.choice(((1, 0), (-1, 0), (0, 1), (0, -1)))
    try:
        conn.logger.bind(tag=TAG).info(
            f"[michel_dance] start bpm={bpm} period={period:.2f}s max={max_sec:.0f}s"
        )
        while True:
            if conn.stop_event.is_set() or getattr(conn, "client_abort", False):
                break
            if time.time() - t0 > max_sec:
                break
            now = time.time()
            if now < next_t:
                await asyncio.sleep(next_t - now)
            # 8박마다 한 박 쉰다 — 이동을 보내지 않고 마지막 자세를 유지한다.
            # 서보 마모·발열을 12.5% 줄이고, 리듬에 여백이 생겨 덜 기계적으로 들린다.
            if i % 8 == 7:
                i += 1
                next_t += period
                continue

            # 방향 결정: 가던 길 / 직각 / 되돌아가기 (무작위)
            r = random.random()
            if r > _DANCE_TURN_KEEP + _DANCE_TURN_RIGHT:
                dyaw, dpitch = -dyaw, -dpitch          # 되돌아가기
            elif r > _DANCE_TURN_KEEP:
                dyaw, dpitch = dpitch, -dyaw           # 직각 회전
            # 가던 방향은 dyaw/dpitch 그대로
            if dyaw == 0 and dpitch == 0:
                dyaw, dpitch = random.choice(((1, 0), (-1, 0), (0, 1), (0, -1)))

            yaw += dyaw * _DANCE_STEP
            pitch += dpitch * _DANCE_STEP

            # 범위 밖이면 안쪽으로 반사
            if yaw < _DANCE_YAW_RANGE[0] or yaw > _DANCE_YAW_RANGE[1]:
                dyaw = -dyaw
                yaw = max(_DANCE_YAW_RANGE[0], min(_DANCE_YAW_RANGE[1], yaw))
            if pitch < _DANCE_PITCH_RANGE[0] or pitch > _DANCE_PITCH_RANGE[1]:
                dpitch = -dpitch
                pitch = max(_DANCE_PITCH_RANGE[0], min(_DANCE_PITCH_RANGE[1], pitch))

            step_ms = int(max(110, min(600, period * 1000 * _DANCE_STEP_RATIO)))
            asyncio.create_task(
                _neck_move(conn, int(round(yaw)) + _DANCE_YAW_OFFSET, int(round(pitch)), step_ms)
            )
            # 4박마다 LED — A/B/C 무작위(교대·색순환·밝기펄스).
            # 2026-12-12: 매 박자 호출은 MCP 큐를 밀어 연결을 끊었다(실측 282회 재연결).
            # 빈도를 1/4로 낮추고 timeout 2초로 실패를 버린다.
            if i % 4 == 0:
                asyncio.create_task(_led_beat(conn, i))
            i += 1
            next_t += period
    except asyncio.CancelledError:
        raise
    except Exception as e:
        try:
            conn.logger.bind(tag=TAG).warning(f"[michel_dance] loop error: {e}")
        except Exception:
            pass
    finally:
        try:
            await _neck_move(conn, _DANCE_HOME[0] + _DANCE_YAW_OFFSET, _DANCE_HOME[1], 600)
        except Exception:
            pass
        try:
            # 춤이 끝나면 링을 끈다(상태 매핑이 다음 전환에서 다시 칠한다)
            from core.providers.tools.device_mcp.mcp_handler import call_mcp_tool

            client = getattr(conn, "mcp_client", None)
            if client is not None:
                await call_mcp_tool(
                    conn, client, "self_led_set",
                    json.dumps({"pattern": "off", "r": 0, "g": 0, "b": 0}), timeout=2,
                )
        except Exception:
            pass
        try:
            conn.logger.bind(tag=TAG).info("[michel_dance] stop")
        except Exception:
            pass


def cancel_dance(conn=None) -> None:
    if conn is None:
        for task in list(_DANCES.values()):
            try:
                task.cancel()
            except Exception:
                pass
        _DANCES.clear()
        return
    task = _DANCES.pop(id(conn), None)
    if task is not None:
        try:
            task.cancel()
        except Exception:
            pass


def start_dance(conn, energy, duration: float, play_at: float = 0.0, bpm: float = 0.0) -> None:
    """곡 BPM(있으면) 또는 energy 근사로 템포를 정해 춤을 건다."""
    cancel_dance(conn)
    try:
        bpm = float(bpm or 0)
    except Exception:
        bpm = 0.0
    if bpm <= 0:
        try:
            bpm = _DANCE_BPM.get(int(energy or 3), 74)
        except Exception:
            bpm = 74
    bpm = max(72.0, min(150.0, bpm))
    max_sec = max(5.0, float(duration or 0) - 2.0)
    _DANCES[id(conn)] = asyncio.create_task(_dance_loop(conn, bpm, max_sec, play_at))


# conn별 자동 다음 곡 체인 (id(conn) -> asyncio.Task)
_CHAINS: dict = {}


def cancel_music_chain(conn=None):
    """대화(새 턴)·터치·새 곡 요청 시 자동 다음 곡 체인과 머리 춤을 멈춘다."""
    cancel_dance(conn)
    if conn is None:
        for task in list(_CHAINS.values()):
            try:
                task.cancel()
            except Exception:
                pass
        _CHAINS.clear()
        return
    task = _CHAINS.pop(id(conn), None)
    if task is not None:
        try:
            task.cancel()
        except Exception:
            pass


async def _chain_next(conn, delay: float):
    """곡이 끝날 시간이 지나면 bc-250에서 다음 곡을 받아 이어서 재생한다."""
    try:
        await asyncio.sleep(max(1.0, delay + 0.4))
        if conn.stop_event.is_set() or getattr(conn, "client_abort", False):
            return
        data = await _bridge_pick("")
        if not data or not data.get("url"):
            return
        cache_dir = _music_cache_dir(conn)
        dest = os.path.join(cache_dir, f"{data.get('id')}.mp3")
        size = 0
        if not (os.path.exists(dest) and os.path.getsize(dest) > 0):
            size = await _download(BRIDGE_BASE + str(data["url"]), dest)
            if size > 0:
                dest = _fixed_ext(dest)
        else:
            size = os.path.getsize(dest)
        if size <= 0:
            return
        if conn.stop_event.is_set() or getattr(conn, "client_abort", False):
            return
        conn.logger.bind(tag=TAG).info(
            f"[michel_music] next id={data.get('id')} {data.get('title')!r} {size}B -> robot"
        )
        _enqueue_file_only(conn, dest)
        dur = _duration_seconds(dest)
        if dur > 5:
            start_dance(conn, data.get("energy"), dur, float(data.get("play_at") or 0.0),
                        float(data.get("bpm") or 0.0))
            _CHAINS[id(conn)] = asyncio.create_task(_chain_next(conn, dur))
    except asyncio.CancelledError:
        raise
    except Exception as e:
        try:
            conn.logger.bind(tag=TAG).error(f"[michel_music] chain error: {e}")
        except Exception:
            pass


async def michel_play_music(conn, song_name: str):
    """bc-250 브리지에서 곡을 골라 로봇으로 재생."""
    query = ""
    if song_name and song_name != "random":
        query = song_name.strip()
    cancel_music_chain(conn)  # 새 곡 요청 → 기존 자동 다음 곡 체인 중단
    # 음악은 로봇 스피커 볼륨을 music 값으로(서버는 원음 송출)
    try:
        from plugins_func.functions.volume_control import apply_volume

        await apply_volume(conn, "music")
    except Exception:
        pass
    try:
        data = await _bridge_pick(query)
        if not data:
            conn.logger.bind(tag=TAG).warning(f"[michel_music] bridge returned empty (query={query!r})")
            _enqueue(conn, "지금은 틀어줄 곡을 못 찾았어. 음악 폴더를 확인해줄래?", None)
            return ActionResponse(action=Action.RESPONSE, result="empty", response="")

        title = data.get("title") or "곡"
        artist = data.get("artist") or ""
        line = data.get("line") or (f"{title}{(', ' + artist) if artist else ''} 틀어줄게")
        stream_url = BRIDGE_BASE + str(data.get("url") or "")

        cache_dir = _music_cache_dir(conn)
        cached = None
        for ext in (".mp3", ".m4a", ".wav", ".flac", ".ogg"):
            p = os.path.join(cache_dir, f"{data.get('id')}{ext}")
            if os.path.exists(p) and os.path.getsize(p) > 0:
                cached = p
                break
        size = 0
        if cached:
            dest = cached
            size = os.path.getsize(dest)
        else:
            dest = os.path.join(cache_dir, f"{data.get('id')}.mp3")
            size = await _download(stream_url, dest)
            if size > 0:
                dest = _fixed_ext(dest)
        if size <= 0:
            conn.logger.bind(tag=TAG).error(f"[michel_music] download failed id={data.get('id')} url={stream_url}")
            _enqueue(conn, "곡을 받아오지 못했어. 잠시 뒤에 다시 말해줄래?", None)
            return ActionResponse(action=Action.RESPONSE, result="download-failed", response="")

        conn.logger.bind(tag=TAG).info(
            f"[michel_music] play id={data.get('id')} {title!r} {size}B -> robot"
        )
        _enqueue(conn, line, dest)
        # 곡이 끝나면 자동으로 다음 곡을 이어 붙인다(터치·새 턴이면 체인 취소).
        dur = _duration_seconds(dest)
        if dur > 5:
            start_dance(conn, data.get("energy"), dur, float(data.get("play_at") or 0.0),
                        float(data.get("bpm") or 0.0))
            _CHAINS[id(conn)] = asyncio.create_task(_chain_next(conn, dur))
        return ActionResponse(action=Action.RECORD, result="playing", response="")
    except Exception as e:
        conn.logger.bind(tag=TAG).error(f"[michel_music] error: {e}, {traceback.format_exc()}")
        return ActionResponse(action=Action.RESPONSE, result=str(e), response="播放音乐时出错了")


@register_function("play_music", play_music_function_desc, ToolType.SYSTEM_CTL)
async def play_music(conn: "ConnectionHandler", song_name: str = "random"):
    return await michel_play_music(conn, song_name)

# ---------------------------------------------------------------- 카메라 보기
# vision_look.py 를 따로 두면 툴 목록에 등록되지 않는 문제가 있었다(2026-12-11 실측:
# registry 에는 있는데 "工具 look_at 不存在"). 이미 정상 로딩되는 이 모듈에 같이 등록한다.
_LOOK_DESC = {
    "type": "function",
    "function": {
        "name": "look_at",
        "description": "사용자가 카메라 앞의 사물을 보여주며 무엇인지 물을 때 호출. 촬영 후 답을 말한다.",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "사진에 대해 물을 말. 비우면 무엇인지 알려달라고 한다.",
                }
            },
        },
    },
}
# 비전 모델이 이 답을 그대로 TTS 로 읽으므로, 말투를 여기서 지정한다.
# (이미지 설명 전용: 짧고 사실만, 페르소나 없음)
_LOOK_DEFAULT_Q = (
    "이 사진에 무엇이 보이는지 한국어로 알려줘. "
    "한두 문장, 사실만, 역할극 없이. "
    "사진에 없는 내용은 지어내지 말고, 숫자·글자는 보이는 그대로."
)


async def michel_look_at(conn, question: str = ""):
    """카메라 촬영 → vision 답변을 그대로 반환."""
    q = (question or "").strip()
    if q:
        q = q + " (한국어 한두 문장, 사실만, 역할극 금지)"
    else:
        q = _LOOK_DEFAULT_Q
    try:
        from core.providers.tools.device_mcp.mcp_handler import call_mcp_tool

        client = getattr(conn, "mcp_client", None)
        if client is None:
            return ActionResponse(action=Action.RESPONSE, result="no-mcp", response="카메라를 쓸 수 없어.")
        raw = await call_mcp_tool(
            conn,
            client,
            "self_camera_take_photo",
            json.dumps({"question": q}, ensure_ascii=False),
            timeout=60,
        )
        # take_photo 는 {"success":true,"action":"RESPONSE","response":"..."} 형태의
        # JSON 문자열을 돌려준다(펌웨어 vision_handler 경유). 그대로 읽으면 TTS 가
        # JSON 을 낭독해 "알아들을 수 없는 응답"이 된다(2026-12-11 실측) → response 만 꺼낸다.
        text = (raw or "").strip()
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                text = str(obj.get("response") or obj.get("text") or "").strip()
        except (json.JSONDecodeError, ValueError):
            pass
        try:
            conn.logger.bind(tag=TAG).info(f"[michel_vision] answer={text[:120]!r}")
        except Exception:
            pass
        if not text:
            return ActionResponse(action=Action.RESPONSE, result="empty",
                                  response="잘 안 보여. 조금 더 가까이 비춰줄래?")
        return ActionResponse(action=Action.RESPONSE, result="ok", response=text)
    except Exception as e:
        try:
            conn.logger.bind(tag=TAG).error(f"[michel_vision] error: {e}")
        except Exception:
            pass
        return ActionResponse(action=Action.RESPONSE, result=str(e), response="사진을 못 찍었어. 다시 해볼래?")


@register_function("look_at", _LOOK_DESC, ToolType.SYSTEM_CTL)
async def look_at(conn: "ConnectionHandler", question: str = ""):
    return await michel_look_at(conn, question)
