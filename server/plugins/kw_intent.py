import json
import re
from typing import Dict, List, TYPE_CHECKING

from ..base import IntentProviderBase
from config.logger import setup_logging

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()

# StackChan: 로컬 LLM은 JSON function_call 출력을 따라오지 못한다(2026-12-10 실측:
# 자연어 응답 + 25.8초). 그래서 의도 분류는 키워드로 즉시 처리하고, 곡 선택(LLM)은
# bc-250 브리지 /music/play 가 담당한다.
MUSIC_WORDS = ("음악", "노래", "뮤직", "song", "music")
# 재생을 '요청'하는 동사가 있어야 음악 의도다. "노래가 참 좋군" 같은 감상평은 대화로 보낸다.
MUSIC_VERBS = ("틀어", "틀자", "틀래", "재생", "들려", "들어", "불러", "켜줘", "켜 줘", "play", "시작", "튼다", "넣어")
MUSIC_STOP_WORDS = ("그만", "꺼", "정지", "멈춰", "스톱", "중지")
# 낭독 의도 — read_text 툴(문서 낭독). 재생 중 터치하면 서버가 일시정지로 처리한다.
READ_WORDS = ("읽어줘", "읽어 줘", "읽어봐", "읽어 봐", "낭독", "책 읽", "소설 읽", "이어서 읽", "읽기 시작", "읽어줄래")
READ_STOP_WORDS = ("읽지 마", "낭독 그만", "그만 읽", "읽기 그만", "읽기 멈춰", "낭독 멈춰")
# 카메라로 보는 의도 — "이거 뭐야", "봐줘" 등. 촬영 후 vision 답을 그대로 읽는다.
# STT 가 "이거 뭐야"를 "이거몰라"로 인식하는 등 변형이 많다(2026-12-11 실측).
# '이거/이게/이것/저거' + (뭐|몰라|뭔지|무엇) 조합을 넓게 잡고, 단독 지시어도 허용한다.
LOOK_WORDS = ("이거 뭐", "이게 뭐", "이것 뭐", "저거 뭐", "뭐야 이거", "뭐지 이거",
              "이거몰라", "이거 몰라", "이게몰라", "이게 몰라", "이거 뭐게", "이게 뭐게",
              "이거 뭔지", "이게 뭔지", "뭔지 알아", "알아봐", "봐줘", "봐 줘", "봐봐",
              "보여줄", "이거 보", "이게 보", "무슨 색", "뭐가 보여", "뭐 보여",
              "이거 알아", "이게 뭐지", "이건 뭐", "이건뭐", "이거 뭐냐", "이게 뭐냐")
# 정규식 보조 — 위 목록에 없는 변형까지 잡는다(지시어 + 의문어).
LOOK_RE = re.compile(r"(이거|이게|이것|저거|이건)\s*(뭐|몰라|뭔|무엇|뭐냐|뭐지)")
EXIT_WORDS = ("잘자", "잘 자", "종료", "그만 대화", "이제 그만")
NAME_STRIP = ("음악", "노래", "뮤직", "좀", "하나", "한곡", "한 곡", "곡", "please")


def _continue() -> str:
    return '{"function_call": {"name": "continue_chat"}}'


def _music(song: str = "random") -> str:
    return json.dumps(
        {"function_call": {"name": "play_music", "arguments": {"song_name": song}}},
        ensure_ascii=False,
    )


def _read(action: str = "start") -> str:
    return json.dumps(
        {"function_call": {"name": "read_text", "arguments": {"action": action}}},
        ensure_ascii=False,
    )


def _look() -> str:
    return json.dumps(
        {"function_call": {"name": "look_at", "arguments": {}}},
        ensure_ascii=False,
    )


class IntentProvider(IntentProviderBase):
    def __init__(self, config):
        super().__init__(config)

    def _extract_song(self, text: str) -> str:
        m = re.search(r"(.+?)\s*(?:틀어|재생해|재생|불러|들려|play)", text)
        if not m:
            return ""
        cand = m.group(1).strip()
        for w in NAME_STRIP:
            cand = cand.replace(w, " ")
        cand = re.sub(r"\s+", " ", cand).strip(" ,.!?~")
        if len(cand) < 2:
            return ""
        return cand

    async def detect_intent(
        self, conn: "ConnectionHandler", dialogue_history: List[Dict], text: str
    ) -> str:
        t = (text or "").strip().lower()
        if not t:
            return _continue()
        # 새 턴이 시작되면 자동 다음 곡 체인을 멈춘다(음악이 이어 붙는 것을 막는다).
        try:
            from plugins_func.functions.play_music import cancel_music_chain

            cancel_music_chain(conn)
        except Exception:
            pass
        if any(w in t for w in EXIT_WORDS):
            return json.dumps(
                {
                    "function_call": {
                        "name": "handle_exit_intent",
                        "arguments": {"say_goodbye": "goodbye"},
                    }
                },
                ensure_ascii=False,
            )
        if any(w in t for w in READ_STOP_WORDS):
            logger.bind(tag=TAG).info(f"[kw_intent] read stop text={t!r}")
            return _read("stop")
        if any(w in t for w in READ_WORDS):
            logger.bind(tag=TAG).info(f"[kw_intent] read start text={t!r}")
            return _read("start")
        if any(w in t for w in LOOK_WORDS) or LOOK_RE.search(t):
            logger.bind(tag=TAG).info(f"[kw_intent] look text={t!r}")
            return _look()
        if any(w in t for w in MUSIC_WORDS) and not any(w in t for w in MUSIC_STOP_WORDS):
            has_verb = any(v in t for v in MUSIC_VERBS)
            compact = t.replace(" ", "").strip(" .?!~,")
            bare = len(compact) <= 6 and compact.endswith(("음악", "노래", "뮤직"))
            if not (has_verb or bare):
                logger.bind(tag=TAG).info(f"[kw_intent] music-word without verb -> chat: {t!r}")
                return _continue()
            song = self._extract_song(t)
            logger.bind(tag=TAG).info(f"[kw_intent] music -> song={song!r} text={t!r}")
            return _music(song) if song else _music("random")
        return _continue()
