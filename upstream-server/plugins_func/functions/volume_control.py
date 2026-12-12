# -*- coding: utf-8 -*-
"""StackChan 로봇 스피커 볼륨 제어 (음성/음악 따로).

서버는 원음 오디오를 보내고, 재생 종류에 따라 로봇 스피커 볼륨을 바꾼다.
- volumes.json: {"voice": 80, "music": 65}  (0~100, 로봇 스피커 기준)
- 로봇 MCP 툴: self.audio_speaker.set_volume (서버에서는 sanitized 이름 사용)
"""
import json
import os

VOLUMES = os.path.join(os.environ.get("STACKCHAN_HOME", r"D:\Stackchan"), "volumes.json")

_last = {"kind": None, "value": None}


def load_volumes() -> dict:
    try:
        with open(VOLUMES, "r", encoding="utf-8") as f:
            v = json.load(f)
    except Exception:
        v = {}
    return {
        "voice": int(v.get("voice", 80)),
        "music": int(v.get("music", 65)),
    }


async def apply_volume(conn, kind: str = "voice", force: bool = False) -> bool:
    """로봇 스피커 볼륨을 **100 고정**한다.

    (로봇 볼륨을 재생 종류별로 바꾸면 안내 멘트까지 작아지는 문제가 있어
     2026-12-10 운영 방침으로 스피커는 100 고정, 실제 볼륨 조절은 서버 gain 으로 처리)
    """
    if conn is None:
        return False
    vol = 100
    if not force and _last["kind"] == kind and _last["value"] == vol:
        return True
    try:
        from core.providers.tools.device_mcp.mcp_handler import call_mcp_tool

        client = getattr(conn, "mcp_client", None)
        if client is None:
            return False
        await call_mcp_tool(
            conn,
            client,
            "self_audio_speaker_set_volume",
            json.dumps({"volume": vol}),
            timeout=8,
        )
        _last["kind"] = kind
        _last["value"] = vol
        print("[volume] %s -> %d" % (kind, vol), flush=True)
        return True
    except Exception as e:
        print("[volume] %s set failed: %s" % (kind, e), flush=True)
        return False
