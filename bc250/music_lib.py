#!/usr/bin/env python3
"""음악 인덱스·선택 라이브러리 (bc-250).

- `~/음악` 아래 오디오 파일을 스캔해 sqlite(`~/.hermes/scripts/music.db`)에 색인한다.
- ID3 태그(mutagen)를 우선 쓰고, 없으면 파일명에서 제목·아티스트를 뽑는다.
- 장르·제목 키워드로 무드(mood)와 에너지를 추정한다(수동 지정 `~/음악/moods.json` 우선).
- `pick()`은 현재 시각대·날씨·요청 키워드를 넣어 한 곡을 고른다(최근 재생 회피).

CLI:
  python3 music_lib.py scan           # 색인(증분)
  python3 music_lib.py pick [--q 잔잔] # 한 곡 고르기
  python3 music_lib.py list 20        # 최근 추가 순
"""
from __future__ import annotations

import datetime
import json
import os
import random
import re
import sqlite3
import time
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
MUSIC_DIR = Path(os.environ.get("MICHEL_MUSIC_DIR") or (HOME / "음악"))
DB = Path(os.environ.get("MICHEL_MUSIC_DB") or (HOME / ".hermes/scripts/music.db"))
MOODS_FILE = MUSIC_DIR / "moods.json"
AUDIO_EXT = {".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aac", ".wma"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    id          INTEGER PRIMARY KEY,
    path        TEXT UNIQUE NOT NULL,
    title       TEXT,
    artist      TEXT,
    album       TEXT,
    genre       TEXT,
    duration    REAL,
    mood        TEXT,
    energy      INTEGER,
    mood_src    TEXT,          -- tag|name|manual
    mtime       REAL,
    size        INTEGER,
    added       REAL,
    last_played REAL,
    play_count  INTEGER DEFAULT 0,
    skip_count  INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mood ON tracks(mood);
CREATE INDEX IF NOT EXISTS idx_last ON tracks(last_played);
"""

# 시간대 → 선호 무드(앞쪽일수록 가중)
BUCKET_MOODS = {
    "새벽": ["calm", "night", "romantic", "focus"],
    "아침": ["bright", "calm", "energetic"],
    "점심때": ["bright", "energetic"],
    "오후": ["energetic", "bright", "focus"],
    "저녁": ["romantic", "calm", "bright"],
    "밤": ["night", "calm", "romantic"],
}

GENRE_RULES = [
    (r"발라드|ballad|acoustic|어쿠스틱|피아노|piano|재즈|jazz|lo-?fi|ambient|앰비언트|chill|newage|뉴에이지",
     "calm"),
    (r"r&b|rnb|알앤비|soul|소울|네오소울", "romantic"),
    (r"힙합|hip-?hop|rap|랩", "focus"),
    (r"클래식|classical|오케스트라|orchestra", "focus"),
    (r"락|rock|메탈|metal|펑크|punk|록", "energetic"),
    (r"댄스|dance|electronic|일렉|edm|house|하우스|테크노|disco|디스코", "energetic"),
    (r"트로트|trot|동요|kids", "bright"),
    (r"팝|pop|아이돌|idol|k-?pop|케이팝|시티팝|citypop", "bright"),
    (r"ost|사운드트랙|soundtrack", "romantic"),
]
# 비슷한 결의 무드 — 요청/날씨가 정확히 일치하는 곡이 없을 때 대신 쓸 후보
MOOD_CLUSTER = {
    "calm": {"calm", "night", "focus", "romantic"},
    "night": {"night", "calm", "romantic"},
    "romantic": {"romantic", "calm", "bright"},
    "bright": {"bright", "energetic", "romantic"},
    "energetic": {"energetic", "bright"},
    "focus": {"focus", "calm", "night"},
}
ENERGY_BY_MOOD = {"energetic": 4, "bright": 3, "romantic": 3, "focus": 2, "calm": 2, "night": 1}

KEYWORD_MOOD = [
    (r"비|rain|우울|슬픈|이별|sad|lonely", "night"),
    (r"밤|night|새벽|dawn|별|moon", "night"),
    (r"사랑|love|그대|너|heart|설렘", "romantic"),
    (r"신나|파티|party|여름|summer|축제|holiday", "energetic"),
    (r"아침|morning|산책|sunshine|햇살", "bright"),
    (r"공부|집중|study|focus|연주|piano", "focus"),
]


# ── 무드 추정 ────────────────────────────────────────────────────────────────
def guess_mood(genre: str, title: str, artist: str = "") -> tuple[str, int, str]:
    """(mood, energy, source) — 태그를 우선, 없으면 제목/파일명 키워드."""
    g = (genre or "").strip()
    text = f"{title or ''} {artist or ''}"
    if g:
        for pat, mood in GENRE_RULES:
            if re.search(pat, g, re.I):
                return mood, ENERGY_BY_MOOD.get(mood, 3), "tag"
    for pat, mood in KEYWORD_MOOD:
        if re.search(pat, text, re.I):
            return mood, ENERGY_BY_MOOD.get(mood, 3), "name"
    if g:
        return "neutral", 3, "tag"
    return "neutral", 3, "name"


# ── 태그 읽기 ────────────────────────────────────────────────────────────────
def read_tags(path: Path) -> dict:
    try:
        from mutagen import File as MFile
    except ImportError:
        return {}
    try:
        f = MFile(str(path), easy=True)
    except Exception:
        return {}
    if f is None:
        return {}
    def first(key: str) -> str:
        try:
            val = f.get(key)
        except Exception:
            return ""
        if isinstance(val, list) and val:
            return str(val[0]).strip()
        return str(val).strip() if val else ""
    duration = 0.0
    try:
        duration = float(getattr(f.info, "length", 0.0) or 0.0)
    except Exception:
        pass
    return {"title": first("title"), "artist": first("artist"),
            "album": first("album"), "genre": first("genre"), "duration": duration}


def parse_name(path: Path) -> tuple[str, str]:
    """'아티스트 - 제목.mp3' / '01. 제목.mp3' 같은 흔한 이름에서 뽑는다."""
    stem = path.stem
    m = re.match(r"^\s*\d{1,3}[.\-_)\s]+(.+)$", stem)
    if m:
        stem = m.group(1)
    if " - " in stem:
        a, t = stem.split(" - ", 1)
        return t.strip(), a.strip()
    return stem.strip(), ""


# ── 색인 ────────────────────────────────────────────────────────────────────
def connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB, timeout=15)
    con.executescript(SCHEMA)
    return con


def load_manual_moods() -> dict:
    """{파일명 또는 상대경로: mood} 수동 지정."""
    if not MOODS_FILE.exists():
        return {}
    try:
        return json.loads(MOODS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def scan(verbose: bool = True) -> dict:
    con = connect()
    manual = load_manual_moods()
    seen, added, updated, removed, failed = set(), 0, 0, 0, 0
    files = [p for p in MUSIC_DIR.rglob("*") if p.suffix.lower() in AUDIO_EXT and p.is_file()]
    for path in files:
        rel = str(path.relative_to(MUSIC_DIR))
        seen.add(rel)
        st = path.stat()
        row = con.execute("SELECT id, mtime, size FROM tracks WHERE path=?", (rel,)).fetchone()
        if row and abs(row[1] - st.st_mtime) < 1 and row[2] == st.st_size:
            continue
        tags = read_tags(path)
        name_title, name_artist = parse_name(path)
        title = tags.get("title") or name_title
        artist = tags.get("artist") or name_artist
        genre = tags.get("genre") or ""
        mood, energy, src = guess_mood(genre, title, artist)
        for key in (rel, path.name, path.stem):
            if key in manual:
                mood = str(manual[key]).strip()
                energy = ENERGY_BY_MOOD.get(mood, energy)
                src = "manual"
                break
        now = time.time()
        try:
            if row:
                con.execute(
                    "UPDATE tracks SET title=?, artist=?, album=?, genre=?, duration=?, mood=?,"
                    " energy=?, mood_src=?, mtime=?, size=? WHERE id=?",
                    (title, artist, tags.get("album", ""), genre, tags.get("duration", 0.0),
                     mood, energy, src, st.st_mtime, st.st_size, row[0]))
                updated += 1
            else:
                con.execute(
                    "INSERT INTO tracks (path,title,artist,album,genre,duration,mood,energy,"
                    "mood_src,mtime,size,added) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rel, title, artist, tags.get("album", ""), genre, tags.get("duration", 0.0),
                     mood, energy, src, st.st_mtime, st.st_size, now))
                added += 1
        except sqlite3.Error:
            failed += 1
    # 사라진 파일 정리
    for (rel,) in con.execute("SELECT path FROM tracks").fetchall():
        if rel not in seen:
            con.execute("DELETE FROM tracks WHERE path=?", (rel,))
            removed += 1
    con.commit()
    total = con.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
    con.close()
    result = {"files": len(files), "added": added, "updated": updated,
              "removed": removed, "failed": failed, "total": total}
    if verbose:
        print(json.dumps(result, ensure_ascii=False))
    return result


# ── 선택 ────────────────────────────────────────────────────────────────────
def time_bucket(hour: int) -> str:
    if 6 <= hour < 11:
        return "아침"
    if 11 <= hour < 14:
        return "점심때"
    if 14 <= hour < 18:
        return "오후"
    if 18 <= hour < 22:
        return "저녁"
    if 22 <= hour < 24:
        return "밤"
    return "새벽"


def weather_mood(weather: dict | None, hour: int) -> str | None:
    """날씨 블록(문자열/딕셔너리)에서 무드 힌트를 뽑는다."""
    if not weather:
        return None
    text = json.dumps(weather, ensure_ascii=False) if isinstance(weather, dict) else str(weather)
    if re.search(r"비|눈|소나기|장마|rain|snow", text):
        return "night"      # 비 오는 날 → 차분·발라드
    m = re.search(r"(-?\d+(?:\.\d+)?)\s*°", text)
    if m:
        try:
            t = float(m.group(1))
        except ValueError:
            t = None
        if t is not None:
            if t >= 28:
                return "energetic"
            if t <= 5:
                return "romantic"
    return None


def request_mood_hint(query: str) -> str | None:
    """사용자가 말한 분위기 키워드 → 무드."""
    q = query or ""
    table = [(r"비\s*오|비오는|빗소리|우중|장마|rain", "calm"),
             (r"잔잔|조용|차분|어쿠스|피아노|발라드", "calm"),
             (r"신나|빠른|파티|댄스|흥|텐션", "energetic"),
             (r"밤|새벽|나른|로파이|lo-?fi", "night"),
             (r"사랑|설레|로맨|달콤", "romantic"),
             (r"집중|공부|일할", "focus"),
             (r"밝|기분|상큼|아침", "bright")]
    for pat, mood in table:
        if re.search(pat, q, re.I):
            return mood
    return None


_LAST_QUERY = ""


def pick(query: str = "", weather: dict | None = None,
         avoid_recent: int = 10, now: datetime.datetime | None = None) -> dict | None:
    """한 곡 고른다. 곡이 없으면 None."""
    global _LAST_QUERY
    _LAST_QUERY = query or ""
    now = now or datetime.datetime.now()
    con = connect()
    rows = con.execute(
        "SELECT id, path, title, artist, genre, mood, energy, last_played, play_count"
        " FROM tracks").fetchall()
    if not rows:
        con.close()
        return None
    recent = [r[0] for r in con.execute(
        "SELECT id FROM tracks WHERE last_played IS NOT NULL"
        " ORDER BY last_played DESC LIMIT ?", (avoid_recent,)).fetchall()]
    con.close()

    bucket = time_bucket(now.hour)
    want = request_mood_hint(query) or weather_mood(weather, now.hour)
    prefs = BUCKET_MOODS.get(bucket, ["calm", "bright"])
    scored = []
    for rid, path, title, artist, genre, mood, energy, last_played, plays in rows:
        score = 0.0
        if want:
            # 요청 키워드·날씨가 있으면 시간대보다 우선한다(비 오는 오후엔 잔잔한 쪽).
            if mood == want:
                score += 7
            elif mood in MOOD_CLUSTER.get(want, set()):
                score += 4
            if mood in prefs:
                score += 1.5 - 0.3 * prefs.index(mood)
        elif mood in prefs:
            score += 4 - prefs.index(mood)          # 정확히 맞는 무드일수록 가점
        if rid in recent:
            score -= 6
        if last_played and (time.time() - last_played) < 1800:
            score -= 3
        if plays == 0:
            score += 1.5                            # 새 곡 우선
        score += random.uniform(0, 1.4)
        scored.append((score, rid, path, title, artist, genre, mood))
    scored.sort(key=lambda x: x[0], reverse=True)
    score, rid, path, title, artist, genre, mood = scored[0]
    con = connect()
    con.execute("UPDATE tracks SET last_played=?, play_count=play_count+1 WHERE id=?",
                (time.time(), rid))
    con.commit()
    con.close()
    return {"id": rid, "path": path, "title": title or Path(path).stem,
            "artist": artist or "", "genre": genre or "", "mood": mood,
            "bucket": bucket, "want": want, "score": round(score, 2)}



# ── 이름 지목 매칭 (한글 발음 ↔ 영문 제목) ────────────────────────────
_CHO_R = ["g", "kk", "n", "d", "tt", "r", "m", "b", "pp", "s", "ss", "", "j",
          "jj", "ch", "k", "t", "p", "h"]
_JUNG_R = ["a", "ae", "ya", "yae", "eo", "e", "yeo", "ye", "o", "wa", "wae",
           "oe", "yo", "u", "wo", "we", "wi", "yu", "eu", "ui", "i"]
_JONG_R = ["", "k", "k", "ks", "n", "nj", "nh", "t", "l", "lk", "lm", "lb",
           "ls", "lt", "lp", "lh", "m", "p", "ps", "t", "t", "ng", "t", "t",
           "k", "t", "p", "t"]


def romanize_hangul(text: str) -> str:
    """한글을 대략적인 로마자로 바꾼다(골든 → goldeun). 매칭용 근사치."""
    out = []
    for ch in text or "":
        code = ord(ch) - 0xAC00
        if 0 <= code < 11172:
            cho, jung, jong = code // 588, (code % 588) // 28, code % 28
            out.append(_CHO_R[cho] + _JUNG_R[jung] + _JONG_R[jong])
        else:
            out.append(ch)
    return "".join(out)


def _skeleton(text: str) -> str:
    """모음·공백·기호를 지운 자음 골격. 골든→gldn, Golden→gldn."""
    s = romanize_hangul(text or "").lower()
    return re.sub(r"[aeiou]", "", re.sub(r"[^a-z]", "", s))


_STOP = {
    "틀어", "틀어줘", "틀어봐", "재생", "들려줘", "들려", "듣고", "듣자", "음악",
    "노래", "곡", "하나", "좀", "해줘", "줘", "please", "play", "music", "song",
    "그거", "이거", "저거", "다시", "지금", "으로", "부터",
    # 형용사·일반명사(제목 부분일치로 오탐되기 쉬움)
    "좋은", "나쁜", "듣기", "어울리는", "어울릴", "분위기", "기분", "느낌",
    "추천", "골라", "골라줘", "플레이", "트는", "틀자", "들어줘",
    "오는", "오늘", "내일", "어제", "날씨", "하루", "때", "거", "것", "게",
    # 호명어 — 남아 있으면 모든 음성 요청이 '제목 지목'으로 오인돼 전체목록(403곡) LLM 을 타
    # 응답이 25초를 넘겨 클라이언트 타임아웃(20초) 재시도로 곡이 갈아치워진다(2026-12-05 사고)
    "비서", "비서야",
    # 재생 제어어 — '다음 곡'의 '다음'이 남으면 또 전체목록 LLM 을 타 25초가 된다
    "다음", "다음곡", "다른", "넘겨", "넘겨줘", "스킵", "skip", "next",
}


def name_query_words(query: str) -> list:
    """명령어·추임새·분위기어를 뺀 '지목 의심' 단어 목록.

    '잔잔한', '신나는', '새벽' 같은 분위기어는 request_mood_hint 로 걸러낸다
    (걸러지지 않으면 모든 무드 요청이 '지목'으로 오인돼 전체목록 LLM 을 타 느려진다).
    """
    words = re.findall(r"[가-힣A-Za-z0-9']{2,}", query or "")
    out = []
    for w in words:
        if w.lower() in _STOP:
            continue
        if request_mood_hint(w):
            continue
        out.append(w)
    return out


def find_by_name(query: str, limit: int = 3) -> list:
    """제목·가수로 곡을 찾는다. 한글 발음도 영문 제목과 맞춰본다.

    반환: [{'id','path','title','artist','genre','mood','score'}] (점수 내림차순)
    """
    q = (query or "").strip()
    if not q:
        return []
    words = name_query_words(q)
    if not words:
        return []
    ql = q.lower()
    con = connect()
    rows = con.execute(
        "SELECT id, path, title, artist, genre, mood FROM tracks").fetchall()
    con.close()

    hits = []
    for rid, path, title, artist, genre, mood in rows:
        t = (title or "").lower()
        a = (artist or "").lower()
        t_sk, a_sk = _skeleton(title or ""), _skeleton(artist or "")
        score = 0.0
        if t and t in ql:
            score += 12
        if a and a in ql:
            score += 8
        for w in words:
            wl = w.lower()
            if wl in a:
                score += 8          # 가수명 지목을 제목 부분일치보다 우선
            elif wl in t:
                score += 6
            w_sk = _skeleton(w)
            if len(w_sk) >= 3:
                if w_sk == t_sk:
                    score += 14          # 골든 → Golden
                elif w_sk in t_sk:
                    score += 7
                elif w_sk == a_sk:
                    score += 10
        if score > 0:
            hits.append({"id": rid, "path": path, "title": title or Path(path).stem,
                         "artist": artist or "", "genre": genre or "",
                         "mood": mood, "score": round(score, 2)})
    hits.sort(key=lambda x: x["score"], reverse=True)
    return hits[:limit]


def mark_played(rid: int) -> None:
    """지목 재생도 재생 기록에 남긴다(최근 회피·통계용)."""
    try:
        con = connect()
        con.execute("UPDATE tracks SET last_played=?, play_count=play_count+1"
                    " WHERE id=?", (time.time(), rid))
        con.commit()
        con.close()
    except sqlite3.Error:
        pass


def line_for(track: dict) -> str:
    """음성으로 읽을 한 줄."""
    mood_kr = {"calm": "잔잔한", "night": "밤에 어울리는", "romantic": "달콤한",
               "bright": "밝은", "energetic": "신나는", "focus": "집중되는",
               "neutral": ""}.get(track.get("mood") or "", "")
    bucket = track.get("bucket") or ""
    title = track.get("title") or "이 곡"
    artist = track.get("artist") or ""
    who = f" — {artist}" if artist else ""
    rain = re.search(r"비\s*오|비오는|빗소리|우중|장마|rain", _LAST_QUERY or "")
    if rain and mood_kr:
        head = f"비 오는 날이라 {mood_kr} 걸로 골랐어. "
    elif bucket and mood_kr:
        head = f"지금 {bucket}이라 {mood_kr} 걸로 골랐어. "
    else:
        head = "이걸로 골랐어. "
    return f"{head}{title}{who}."


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    if cmd == "scan":
        scan()
    elif cmd == "pick":
        q = ""
        if "--q" in sys.argv:
            q = sys.argv[sys.argv.index("--q") + 1]
        t = pick(query=q)
        print(json.dumps(t, ensure_ascii=False) if t else "곡 없음")
        if t:
            print(line_for(t))
    elif cmd == "list":
        n = int(sys.argv[2]) if len(sys.argv) > 2 else 20
        con = connect()
        for r in con.execute("SELECT id,title,artist,genre,mood,play_count FROM tracks"
                             " ORDER BY added DESC LIMIT ?", (n,)):
            print(r)
        print("total:", con.execute("SELECT COUNT(*) FROM tracks").fetchone()[0])
    else:
        print("usage: music_lib.py scan|pick|list")
