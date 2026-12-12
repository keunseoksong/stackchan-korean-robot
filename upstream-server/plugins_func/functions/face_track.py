"""face_track — 로봇 카메라로 얼굴을 찾아 고개를 돌린다.

펌웨어 `self.camera.snapshot`(base64 JPEG) → cv2 YuNet 검출 → `self.neck.set_angles`.
대화·음악·낭독 중에는 건너뛴다(서보 충돌 방지).

연결마다 하나의 태스크로 돈다. connection.py 가 `face_track_loop(self)` 를 띄운다.
"""

import asyncio
import base64
import json
import os
import time

# 서버는 auto_import_modules 로 이 파일을 import 한다. cv2/numpy 가 없는 인터프리터
# 환경(예: site-packages 가 다른 런타임)에서는 import 실패가 서버 기동 자체를 막는다.
# 그래서 여기서는 조용히 비활성화하고(=이 모듈을 import 만 하고 루프를 안 돌림),
# 실제 루프는 face_track_loop 안에서 다시 import 해 확인한다.
# cv2/numpy 는 사용자 site-packages 에 설치돼 있고, 서버를 띄우는 인터프리터 설정에 따라
# sys.path 에 없을 수 있다(직접 실행은 되는데 서버에서만 ModuleNotFoundError, 2026-12-11).
# 경로를 먼저 보강한 뒤 import 한다.
import site as _site
import sys as _sys

for _p in (
    getattr(_site, "getusersitepackages", lambda: "")(),
    os.path.join(os.path.expanduser("~"), "AppData", "Roaming", "Python", "Python313", "site-packages"),
    os.path.join(os.path.expanduser("~"), "AppData", "Roaming", "Python", "Python312", "site-packages"),
):
    try:
        if _p and os.path.isdir(_p) and _p not in _sys.path:
            _sys.path.append(_p)
    except Exception:
        pass

try:
    import cv2
    import numpy as np

    _HAVE_CV = True
except Exception as _e:  # pragma: no cover
    cv2 = None
    np = None
    _HAVE_CV = False
    _CV_ERR = repr(_e)

TAG = "face_track"

# face_track.py 는 <BASE>\src\main\xiaozhi-server\plugins_func\functions 에 복사된다.
# 모델은 <BASE>\models\yunet.onnx 하나만 쓴다(경로 계산으로 틀리기 쉬워 후보를 순서대로 확인).
_CANDS = [
    r"D:\Stackchan\models\yunet.onnx",
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))))), "models", "yunet.onnx"),
]
MODEL = next((p for p in _CANDS if os.path.exists(p)), _CANDS[0])

INTERVAL = 0.9          # 촬영 주기(초)
YAW_GAIN = 22.0         # 화면 오차(정규화 -1..1) → 각도
PITCH_GAIN = 16.0
YAW_LIMIT = 35
PITCH_MIN, PITCH_MAX = 8, 45
DEADBAND = 0.18         # 중앙 근처에서는 움직이지 않는다(서보 떨림 방지)
MOVE_MS = 500

_model = None
_model_size = (0, 0)


def _get_model(w, h):
    global _model, _model_size
    if not _HAVE_CV:
        return None
    if _model is None or _model_size != (w, h):
        _model = cv2.FaceDetectorYN.create(MODEL, "", (w, h), 0.6, 0.3, 5000)
        _model_size = (w, h)
    return _model


async def _call(conn, name, args, timeout=12):
    from core.providers.tools.device_mcp.mcp_handler import call_mcp_tool

    client = getattr(conn, "mcp_client", None)
    if client is None:
        return None
    return await call_mcp_tool(conn, client, name, json.dumps(args), timeout=timeout)


async def _neck(conn, yaw, pitch):
    yaw = max(-YAW_LIMIT, min(YAW_LIMIT, int(round(yaw))))
    pitch = max(PITCH_MIN, min(PITCH_MAX, int(round(pitch))))
    try:
        await _call(conn, "self_neck_set_angles",
                    {"yaw": yaw, "pitch": pitch, "duration_ms": MOVE_MS}, timeout=6)
    except Exception:
        pass


def _decode(b64_text):
    """snapshot 반환은 base64 문자열. JSON 으로 감싸 와도 대응한다."""
    t = (b64_text or "").strip()
    if not t:
        return None
    if t.startswith("{"):
        try:
            obj = json.loads(t)
            t = obj.get("image") or obj.get("response") or obj.get("text") or ""
        except Exception:
            return None
    t = t.strip().strip('"')
    if t.startswith("data:image"):
        t = t.split(",", 1)[-1]
    try:
        raw = base64.b64decode(t, validate=False)
    except Exception:
        return None
    if len(raw) < 200:
        return None
    return cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)


def _busy(conn):
    """대화·음악·낭독 중이면 True(추적 쉼)."""
    try:
        if getattr(conn, "client_is_speaking", False):
            return True
        if getattr(conn, "client_abort", False):
            return True
    except Exception:
        pass
    # 음악 체인이 돌고 있으면 춤이 서보를 쓰고 있다
    try:
        from plugins_func.functions.play_music import _CHAINS, _DANCES

        if _CHAINS.get(id(conn)) or _DANCES.get(id(conn)):
            return True
    except Exception:
        pass
    return False


async def face_track_loop(conn, interval=INTERVAL):
    """연결 수명 동안 도는 얼굴 추적 루프."""
    logger = getattr(conn, "logger", None)
    if not _HAVE_CV:
        if logger:
            logger.bind(tag=TAG).warning(
                f"[face] cv2/numpy 없음 — 얼굴 추적 비활성 err={globals().get('_CV_ERR')}"
            )
        return
    yaw = 0.0
    pitch = 20.0
    misses = 0
    try:
        if logger:
            logger.bind(tag=TAG).info(f"[face] start model={os.path.basename(MODEL)}")
        while not conn.stop_event.is_set():
            await asyncio.sleep(interval)
            if conn.stop_event.is_set():
                break
            if _busy(conn):
                continue
            raw = None
            try:
                raw = await _call(conn, "self_camera_snapshot", {}, timeout=12)
            except Exception as e:
                misses += 1
                if misses % 20 == 1 and logger:
                    logger.bind(tag=TAG).debug(f"[face] snapshot err: {e}")
                if misses > 60:
                    if logger:
                        logger.bind(tag=TAG).warning("[face] too many failures — stop")
                    return
                continue
            img = _decode(raw if isinstance(raw, str) else "")
            if img is None:
                misses += 1
                continue
            h, w = img.shape[:2]
            try:
                det = _get_model(w, h)
                det.setInputSize((w, h))
                _, faces = det.detect(img)
            except Exception as e:
                if logger:
                    logger.bind(tag=TAG).debug(f"[face] detect err: {e}")
                continue
            if faces is None or len(faces) == 0:
                misses += 1
                # 10회(약 9초) 연속 없으면 중앙으로 서서히 복귀
                if misses == 10:
                    yaw, pitch = 0.0, 20.0
                    await _neck(conn, yaw, pitch)
                continue
            misses = 0
            # 가장 큰 얼굴
            best = max(faces, key=lambda f: f[2] * f[3])
            cx = best[0] + best[2] / 2.0
            cy = best[1] + best[3] / 2.0
            nx = (cx / w) * 2.0 - 1.0      # -1(좌) .. 1(우)
            ny = (cy / h) * 2.0 - 1.0      # -1(위) .. 1(아래)
            if abs(nx) > DEADBAND:
                yaw += (nx - (DEADBAND if nx > 0 else -DEADBAND)) * YAW_GAIN * 0.35
            if abs(ny) > DEADBAND:
                # 화면에서 아래(ny>0) → 고개를 내린다(pitch 감소)
                pitch -= (ny - (DEADBAND if ny > 0 else -DEADBAND)) * PITCH_GAIN * 0.35
            await _neck(conn, yaw, pitch)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        if logger:
            logger.bind(tag=TAG).warning(f"[face] loop error: {e}")
    finally:
        try:
            await _neck(conn, 0, 20)
        except Exception:
            pass
        if logger:
            logger.bind(tag=TAG).info("[face] stop")
