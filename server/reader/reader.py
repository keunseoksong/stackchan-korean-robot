# -*- coding: utf-8 -*-
"""문서 낭독기 백엔드 — 추출·문장분리·감정태깅·이어읽기·합성.

구조
  library/<slug>/source.<ext>  원본 사본
  library/<slug>/text.txt      추출 본문
  library/<slug>/script.json   문장별 instruct(감정 지시)
  library/<slug>/state.json    {"idx": 마지막 문장, "updated": ISO}
  library/<slug>/meta.json     제목·출처·문장 수·태깅 여부

TTS 서버는 http://<GPU2080>:8791/v1/audio/speech (TTS_STT_Server).
감정 태깅은 로컬 LLM(koboldcpp 등) → 실패해도 낭독은 계속된다.
"""
from __future__ import annotations

import datetime as _dt
import io
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
import wave

_HERE = os.path.dirname(os.path.abspath(__file__))        # ...\overlay\app
ROOT = os.path.dirname(os.path.dirname(_HERE))            # ...\SpeechToSpeech (앱 루트)
LIB = os.path.join(ROOT, "library")

SPEAK_URL = os.environ.get("MICHEL_TTS_URL", "http://<GPU2080>:8791/v1/audio/speech")
TAG_MODEL_DEFAULT = "model"

SUPPORTED = (".txt", ".md", ".docx", ".pdf")
MAX_SENT = 220


# ---------------------------------------------------------------- 추출
def _decode_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp949", "euc-kr"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


_VENDOR = os.path.join(ROOT, "overlay", "app", "_vendor")


def _venv_site() -> str:
    return os.path.join(ROOT, "overlay", ".venv", "Lib", "site-packages")


def _import_pypdf():
    """pypdf: 벤더(_vendor) → 앱 site-packages → 개발 venv 순으로 시도."""
    import sys

    for p in (_VENDOR, _venv_site()):
        if os.path.isdir(p) and p not in sys.path:
            sys.path.append(p)
    from pypdf import PdfReader  # noqa: PLC0415

    return PdfReader


def _docx_text(path: str) -> str:
    """python-docx 없이 docx(zip+xml)에서 문단 텍스트를 뽑는다 — 표준 라이브러리만 사용."""
    import zipfile
    import xml.etree.ElementTree as ET

    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    out: list[str] = []
    with zipfile.ZipFile(path) as z:
        names = ["word/document.xml"] + [n for n in z.namelist()
                                         if n.startswith("word/header") or n.startswith("word/footer")]
        for name in names:
            if name not in z.namelist():
                continue
            try:
                root = ET.fromstring(z.read(name))
            except Exception:
                continue
            for para in root.iter(ns + "p"):
                txt = "".join(t.text or "" for t in para.iter(ns + "t")).strip()
                if txt:
                    out.append(txt)
    return "\n".join(out)


def extract_text(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in (".txt", ".md"):
        return _decode_text(open(path, "rb").read())
    if ext == ".docx":
        try:
            return _docx_text(path)
        except Exception:
            import docx  # python-docx가 있으면 그쪽이 더 정확

            d = docx.Document(path)
            parts = [p.text for p in d.paragraphs]
            for t in d.tables:
                for row in t.rows:
                    parts.append(" | ".join(c.text.strip() for c in row.cells))
            return "\n".join(x for x in parts if x is not None)
    if ext == ".pdf":
        PdfReader = _import_pypdf()
        r = PdfReader(path)
        out = []
        for pg in r.pages:
            try:
                out.append(pg.extract_text() or "")
            except Exception:
                continue
        return "\n".join(out)
    raise ValueError(f"지원하지 않는 형식: {ext}")


# ---------------------------------------------------------------- 분리
_CLOSERS = "\"'”’」』)]}】》"
_LETTER = re.compile(r"[가-힣A-Za-z]")
_HANGUL = re.compile(r"[가-힣]")
_TERM = ".!?。！？…\"'”’」』)]}】》"


_TIGHT_TOKENS = set(
    # 조사·어미: 줄바꿈 직후에 한두 글자로 떨어지면 앞말에 붙는 것이 정상
    "의 은 는 이 가 을 를 에 로 와 과 도 만 께 서 며 고 나 면 자 다 요 죠 지 게 냐 니 워 어 아 야 랑 든"
    .split()
)


def _tight_head(s: str) -> bool:
    """다음 줄이 조사/어미로 시작하면 앞 단어에 붙인다('가문'+'의' → '가문의')."""
    tok = s.split(" ", 1)[0]
    return len(tok) <= 1 and tok in _TIGHT_TOKENS


def rejoin_paragraphs(text: str) -> str:
    """줄바꿈으로 끊긴 문장을 문단 단위로 되돌린다(형식 자동 판별).

    판별 순서
    1) 줄 길이가 거의 일정(중앙값 ≥ 최대값의 80%)하면 '고정 폭 줄바꿈'으로 본다.
       아니면 각 줄이 이미 문단인 파일이므로 **손대지 않는다**.
    2) 고정 폭일 때 이어붙이는 방식:
       - 다음 줄의 들여쓰기가 첫 줄보다 **많으면** 실제 띄어쓰기 경계 → 공백 1칸
       - 같으면 단어 중간에서 잘린 것 → 공백 없이 붙임
       - 들여쓰기 신호가 거의 없으면(전부 같은 들여쓰기) 길이 기준으로 판단
    3) 한글 양쪽이 아닌 경우(영문·숫자·기호)는 공백을 넣는다.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    rows: list[tuple[int, str]] = []
    for ln in text.splitlines():
        if not ln.strip():
            continue  # 빈 줄은 무시(하드랩 파일에는 줄마다 끼어 있기도 하다)
        rows.append((len(ln) - len(ln.lstrip(" ")), ln.strip()))
    if not rows:
        return text

    lens = sorted(len(s) for _, s in rows)
    med = lens[len(lens) // 2]
    p90 = lens[min(len(lens) - 1, int(len(lens) * 0.9))]
    if p90 <= 0 or med < p90 * 0.8:
        return text  # 고정 폭이 아님 → 줄바꿈을 그대로 문단으로 사용

    base_indent = min(ind for ind, _ in rows)
    indents = [ind for ind, _ in rows]
    extra_ratio = sum(1 for ind in indents if ind > base_indent) / max(1, len(indents))
    use_indent = 0.05 < extra_ratio < 0.95   # 편향되면 서식일 뿐이므로 무시

    out: list[str] = []
    buf = ""
    prev_len = 0
    width = med
    for ind, s in rows:
        if not buf:
            buf = s
        else:
            if use_indent:
                tight = ind <= base_indent
            else:
                tight = prev_len >= width - 2
            if _tight_head(s):
                tight = True   # 조사·어미로 시작 → 앞말에 붙인다
            if not (_HANGUL.match(buf[-1]) and _HANGUL.match(s[0])):
                tight = False
            buf = buf + ("" if tight else " ") + s
        prev_len = len(s)
        if buf and buf[-1] in _TERM:
            out.append(buf)
            buf = ""
    if buf:
        out.append(buf)
    return "\n".join(out)


def _is_junk(text: str) -> bool:
    """페이지 번호·구분선·기호만 있는 줄은 낭독에서 뺀다."""
    t = text.strip()
    if len(_LETTER.findall(t)) < 2:
        return True
    if re.fullmatch(r"[-=_*~#·.\s\d]+", t):
        return True
    return False


def _normalize_spaces(s: str) -> str:
    """연속 공백·전각공백·NBSP를 한 칸으로 줄인다(긴 침묵 방지)."""
    return re.sub(r"[ \t\u00a0\u3000]+", " ", s).strip()


_QUOTE_CODES = (34, 0x201C, 0x201D, 0x2018, 0x2019, 0x00AB, 0x00BB,
                0x300C, 0x300D, 0x300E, 0x300F)
_QUOTE_CH = "".join(chr(c) for c in _QUOTE_CODES)


def _split_line(line: str) -> list[str]:
    """문장 경계에서 자르되 닫는 따옴표/괄호는 앞 문장에 붙인다.

    따옴표 안(대사)에서는 문장부호로 자르지 않는다.
    """
    out: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(line)
    in_q = False
    while i < n:
        ch = line[i]
        buf.append(ch)
        if ch in _QUOTE_CH:
            in_q = not in_q
            i += 1
            continue
        if ch in ".!?。！？…":
            if in_q:
                i += 1
                continue
            j = i + 1
            while j < n and line[j] in _CLOSERS:
                buf.append(line[j])
                j += 1
            if j >= n or line[j].isspace():
                piece = "".join(buf).strip()
                if piece:
                    out.append(piece)
                buf = []
                i = j
                continue
            i = j
            continue
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


_END_OK = re.compile(r'[.!?…"\'\u201d\u2019\u00bb\u300d\u300f\)\]]\s*$')


_NOISE_SEP = re.compile(r"^[=\-_*~#+]{4,}$")


def _drop_headers(lines: list[str]) -> list[str]:
    """반복 구분선(====)과 여러 번 되풀이되는 짧은 줄(페이지 표제)을 버린다.

    장 번호가 붙은 소제목('1. 태양을...')은 남긴다.
    """
    freq: dict[str, int] = {}
    for s in lines:
        if 2 <= len(s) <= 20:
            freq[s] = freq.get(s, 0) + 1
    out: list[str] = []
    for s in lines:
        if _NOISE_SEP.match(s):
            continue
        if re.match(r"^\d{1,3}\s*[\.\)]\s*\S", s) and len(s) < 40:
            out.append(s)
            continue
        if 2 <= len(s) <= 20 and freq.get(s, 0) >= 3:
            continue
        out.append(s)
    return out


def join_hardwrap(text: str) -> str:
    """줄바꿈으로 끊긴 문장을 문장부호 기준으로 이어 붙인다.

    rejoin_paragraphs 가 고정폭 판별에 실패하면 원본을 그대로 돌려주기 때문에
    줄바꿈이 남아 낭독이 어색해진다(실측).
      · 앞 줄이 문장부호로 끝나지 않았으면 다음 줄을 붙인다
      · 붙일 때는 **조사·어미 한 글자로 시작할 때만** 공백 없이 붙인다.
        '한글+한글이면 무조건 붙임'은 오판이 75%였다(역시+팔을 → 역시팔을).
      · '1. 제목' 소제목과 목록 기호는 그대로 둔다
      · 반복 구분선·페이지 표제는 먼저 제거한다
    """
    lines = _drop_headers([ln.strip() for ln in text.splitlines() if ln.strip()])
    out: list[str] = []
    for s in lines:
        if re.match(r"^\d{1,3}\s*[\.\)]\s*\S", s) and len(s) < 40:
            out.append(s)
            continue
        if out and out[-1] and not _END_OK.search(out[-1]) \
                and not s.startswith(("-", "·", "•", "※", "*", "○", "●", "◆", "▶")):
            prev = out[-1]
            tight = bool(_tight_head(s))          # 조사·어미 한 글자만 붙인다
            out[-1] = prev.rstrip() + ("" if tight else " ") + s
        else:
            out.append(s)
    return "\n".join(out)


def split_sentences(text: str) -> list[dict]:
    """문단 → 문장. [{i, p, text}] (i=문장번호, p=문단번호)"""
    out: list[dict] = []
    para_idx = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            para_idx += 1
            continue
        for c in _split_line(line):
            # 너무 긴 문장은 쉼표·가운뎃점에서 한 번 더 자른다
            while len(c) > MAX_SENT:
                cut = max(c.rfind(",", 0, MAX_SENT), c.rfind("·", 0, MAX_SENT),
                          c.rfind(";", 0, MAX_SENT), c.rfind(" ", 0, MAX_SENT))
                if cut < 40:
                    cut = MAX_SENT
                piece, c = c[:cut + 1].strip(), c[cut + 1:].strip()
                if piece:
                    out.append({"i": len(out), "p": para_idx, "text": piece})
            if c:
                out.append({"i": len(out), "p": para_idx, "text": c})
        para_idx += 1
    # 공백 정리 + 노이즈 제거 후 번호를 다시 매긴다
    cleaned: list[dict] = []
    for s in out:
        t = _normalize_spaces(s["text"])
        if t and not _is_junk(t):
            cleaned.append({"i": len(cleaned), "p": s["p"], "text": t})
    return cleaned


def resplit_document(slug: str) -> dict:
    """기존 문서를 최신 규칙으로 다시 자른다(원본 사본에서 다시 추출, 진행률은 비율 보존)."""
    d = os.path.join(LIB, slug)
    text = ""
    src = next((f for f in sorted(os.listdir(d)) if f.lower().startswith("source.")), None)
    if src:
        try:
            text = extract_text(os.path.join(d, src))
        except Exception:
            text = ""
    if not text.strip():
        text = open(os.path.join(d, "text.txt"), encoding="utf-8").read()
    text = join_hardwrap(rejoin_paragraphs(text))
    open(os.path.join(d, "text.txt"), "w", encoding="utf-8").write(text)
    sents = split_sentences(text)
    if not sents:
        return {"sentences": 0}

    meta = {}
    mp = os.path.join(d, "meta.json")
    if os.path.isfile(mp):
        try:
            meta = json.load(open(mp, encoding="utf-8"))
        except Exception:
            meta = {}
    old_total = max(1, int(meta.get("sentences") or 1))
    st = load_state(slug)
    ratio = min(1.0, max(0.0, float(st.get("idx") or 0) / old_total))
    new_idx = int(round(ratio * (len(sents) - 1)))

    script = {"sentences": [
        {"i": s["i"], "p": s["p"], "text": s["text"],
         "instruct": rule_instruct(s["text"])}
        for s in sents
    ]}
    json.dump(script, open(os.path.join(d, "script.json"), "w", encoding="utf-8"),
              ensure_ascii=False)
    meta.update({"sentences": len(sents), "chars": len(text), "tagged": True})
    json.dump(meta, open(mp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    save_state(slug, new_idx)
    return {"sentences": len(sents), "idx": new_idx}


# ---------------------------------------------------------------- 감정 태깅
# 1) 규칙 기반(기본) — 즉시·오프라인. 문장부호·대사·길이로 낭독 지시를 만든다.
# 2) LLM(선택) — 로컬 원시 모델이 떠 있을 때만. 페르소나 프로필은 지시문을 무시하므로 쓰지 않는다.
TAG_SYS = (
    "너는 소설 낭독 감독이다. 주어진 문단을 어떻게 읽어야 하는지 한국어 지시문 하나로 답한다.\n"
    "규칙: ①20자 이내 ②감정·속도·음량만 ③따옴표·설명·번호 금지 ④본문을 절대 다시 쓰지 않는다.\n"
    "예: 차분하게 천천히 / 속삭이듯 낮게 / 격앙되어 빠르게 / 담담하게 보통 속도로"
)


def rule_instruct(paragraph: str) -> str:
    """문단 성격으로 낭독 지시를 정한다(결정적·즉시)."""
    t = (paragraph or "").strip()
    if not t:
        return "담담하게 보통 속도로"
    n = len(t)
    q = ("?" in t) or ("？" in t)
    ex = ("!" in t) or ("！" in t)
    ell = ("…" in t) or ("..." in t)
    dialog = any(c in t for c in '"“”「」『』')
    many_punct = sum(t.count(c) for c in "!?！？") >= 2

    if ex and many_punct:
        return "격앙되어 빠르고 크게"
    if ex:
        return "놀라서 크게 빠르게"
    if q and dialog:
        return "의문을 담아 낮게 천천히"
    if q:
        return "궁금한 듯 살짝 올려서"
    if ell:
        return "머뭇거리며 느리고 낮게"
    if dialog:
        return "대사처럼 또렷하게"
    if n >= 200:
        return "차분하게 보통 속도로"
    if n <= 30:
        return "짧고 단호하게"
    return "담담하게 천천히"


def _llm_instruct(paragraph: str, url: str, model: str, timeout: float = 20.0) -> str | None:
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": TAG_SYS},
            {"role": "user", "content": paragraph[:600]},
        ],
        "max_tokens": 60,
        "temperature": 0.4,
        "reasoning_effort": "none",
    }
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        raw = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")
        j = json.loads(raw)
        msg = j["choices"][0]["message"]
        txt = (msg.get("content") or msg.get("reasoning_content") or "").strip()
        txt = re.sub(r"^[\s\"'\[\(]+|[\s\"'\]\)]+$", "", txt)
        txt = txt.splitlines()[0].strip() if txt else ""
        # 검증: 짧고, 본문을 되풀이하지 않고, 페르소나 잡담이 아닌 것
        if not txt or len(txt) > 40:
            return None
        if any(bad in txt for bad in ("운영자", "비서", "어머", "네가", "너는")):
            return None
        return txt
    except Exception:
        return None


def tag_paragraphs(paras: dict[int, str], url: str | None = None,
                   model: str = TAG_MODEL_DEFAULT) -> dict[int, str | None]:
    """문단번호 -> 낭독 지시. LLM이 쓸 수 있으면 LLM, 아니면 규칙."""
    out: dict[int, str | None] = {}
    for p, text in paras.items():
        val = None
        if url:
            val = _llm_instruct(text, url, model)
        out[p] = val or rule_instruct(text)
    return out


# ---------------------------------------------------------------- 라이브러리
def _slug(title: str) -> str:
    base = re.sub(r"[^\w가-힣\- ]+", "", title).strip().replace(" ", "_")[:40] or "문서"
    stamp = f"{_dt.datetime.now():%Y-%m-%d_%H%M}"
    slug = f"{stamp}_{base}"
    n = 2
    while os.path.isdir(os.path.join(LIB, slug)):
        slug = f"{stamp}_{base}_{n}"
        n += 1
    return slug


def _ensure_lib() -> None:
    os.makedirs(LIB, exist_ok=True)


def add_document(path: str, tag: bool = True,
                 tag_url: str | None = None, tag_model: str = TAG_MODEL_DEFAULT) -> dict:
    """파일 → 라이브러리 등록 + 감정 태깅(기본 규칙 기반, 즉시). 등록된 문서 dict 반환."""
    _ensure_lib()
    ext = os.path.splitext(path)[1].lower()
    if ext not in SUPPORTED:
        raise ValueError(f"지원하지 않는 형식: {ext}")

    text = extract_text(path).strip()
    if not text:
        raise ValueError("본문을 추출하지 못했습니다(스캔 PDF면 OCR 필요)")
    text = join_hardwrap(rejoin_paragraphs(text)).strip()

    title = os.path.splitext(os.path.basename(path))[0]
    slug = _slug(title)
    d = os.path.join(LIB, slug)
    os.makedirs(d, exist_ok=True)
    shutil.copy2(path, os.path.join(d, "source" + ext))
    open(os.path.join(d, "text.txt"), "w", encoding="utf-8").write(text)

    sents = split_sentences(text)
    paras: dict[int, str] = {}
    for s in sents:
        paras.setdefault(s["p"], "")
        if len(paras[s["p"]]) < 1200:
            paras[s["p"]] += s["text"] + " "

    # 감정 지시(instruct) 폐지 — 태깅하지 않는다(합성이 2배 느려지고 특정 지시에서 멈춤).
    tag_map: dict[int, str | None] = {p: None for p in paras}
    tagged = False

    script = {"sentences": [
        {"i": s["i"], "p": s["p"], "text": s["text"], "instruct": tag_map.get(s["p"])}
        for s in sents
    ]}
    json.dump(script, open(os.path.join(d, "script.json"), "w", encoding="utf-8"),
              ensure_ascii=False)
    save_state(slug, 0)

    meta = {
        "slug": slug, "title": title, "source": os.path.basename(path), "ext": ext,
        "chars": len(text), "sentences": len(sents), "tagged": tagged,
        "created": _dt.datetime.now().isoformat(timespec="seconds"),
    }
    json.dump(meta, open(os.path.join(d, "meta.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    return meta


def list_documents() -> list[dict]:
    _ensure_lib()
    docs = []
    for name in sorted(os.listdir(LIB)):
        d = os.path.join(LIB, name)
        mp = os.path.join(d, "meta.json")
        if not os.path.isfile(mp):
            continue
        try:
            meta = json.load(open(mp, encoding="utf-8"))
        except Exception:
            continue
        st = load_state(name)
        total = max(1, int(meta.get("sentences") or 1))
        idx = min(int(st.get("idx") or 0), total - 1)
        meta["idx"] = idx
        meta["percent"] = int(round(idx / total * 100))
        meta["updated"] = st.get("updated")
        docs.append(meta)
    docs.sort(key=lambda m: m.get("updated") or m.get("created") or "", reverse=True)
    return docs


def load_script(slug: str) -> dict:
    p = os.path.join(LIB, slug, "script.json")
    return json.load(open(p, encoding="utf-8")) if os.path.isfile(p) else {"sentences": []}


def load_state(slug: str) -> dict:
    p = os.path.join(LIB, slug, "state.json")
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return {"idx": 0}


def save_state(slug: str, idx: int) -> None:
    p = os.path.join(LIB, slug, "state.json")
    json.dump({"idx": int(idx), "updated": _dt.datetime.now().isoformat(timespec="seconds")},
              open(p, "w", encoding="utf-8"), ensure_ascii=False)


def remove_document(slug: str) -> None:
    """삭제 대신 trash 폴더로 이동."""
    src = os.path.join(LIB, slug)
    if not os.path.isdir(src):
        return
    dst_dir = os.path.join(LIB, "_trash")
    os.makedirs(dst_dir, exist_ok=True)
    shutil.move(src, os.path.join(dst_dir, slug + f"_{_dt.datetime.now():%H%M%S}"))


# ---------------------------------------------------------------- 합성
def speak(text: str, instruct: str | None = None, speaker: str = "sohee",
          language: str = "korean", timeout: float = 180.0) -> bytes:
    """TTS 서버(/v1/audio/speech) → WAV bytes.

    서버는 raw PCM16을 돌려주므로 여기서 WAV로 감싼다.
    (instruct는 현재 서버가 지원하지 않아 무시된다)
    """
    import numpy as np

    body = json.dumps({"input": text, "voice": speaker, "language": language,
                       "response_format": "pcm"}, ensure_ascii=False).encode()
    req = urllib.request.Request(SPEAK_URL, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        pcm = resp.read()
        sr = int(resp.headers.get("X-Sample-Rate") or 24000)
    a = np.frombuffer(pcm, dtype=np.int16)
    return _wav_rebuild(a, sr)


def read_wav(data: bytes):
    """WAV bytes -> (float32 mono array, sample_rate)"""
    import numpy as np

    with wave.open(io.BytesIO(data), "rb") as w:
        sr = w.getframerate()
        n = w.getnframes()
        ch = w.getnchannels()
        raw = w.readframes(n)
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1)
    return a, sr


def apply_speed(wav_bytes: bytes, factor: float) -> bytes:
    """피치를 유지한 채 재생 속도를 바꾼다(sox tempo). 실패하면 원본을 돌려준다."""
    try:
        f = float(factor)
    except Exception:
        return wav_bytes
    if abs(f - 1.0) < 0.02:
        return wav_bytes
    f = max(0.6, min(2.2, f))

    sox = None
    for cand in (os.path.join(ROOT, "tools", "sox", "sox.exe"),
                 os.path.join(ROOT, "tools", "sox", "sox")):
        if os.path.isfile(cand):
            sox = cand
            break
    if sox is None:
        return wav_bytes

    d = os.path.join(ROOT, "logs")
    os.makedirs(d, exist_ok=True)
    tag = f"{os.getpid()}_{int(time.time()*1000)%100000}"
    src = os.path.join(d, f"_sp_{tag}_in.wav")
    dst = os.path.join(d, f"_sp_{tag}_out.wav")
    try:
        with open(src, "wb") as fh:
            fh.write(wav_bytes)
        flags = 0x08000000 if os.name == "nt" else 0   # CREATE_NO_WINDOW — 콘솔 깜박임 방지
        r = subprocess.run([sox, src, dst, "tempo", f"{f:.3f}"],
                           capture_output=True, timeout=60, creationflags=flags)
        if r.returncode == 0 and os.path.isfile(dst):
            return open(dst, "rb").read()
        return wav_bytes
    except Exception:
        return wav_bytes
    finally:
        for p in (src, dst):
            try:
                os.remove(p)
            except Exception:
                pass


# ---------------------------------------------------------------- 낭독 파이프라인 (A안)
# 실측 근거(2026-11-25, 3540 엔진 /speak):
#   · 22자 문장 1회: 오디오 6.40s 중 실제 발화 3.55s → 앞 1.59s·뒤 1.27s가 무음
#   · 짧은 문장 3개 개별 호출 = 오디오 8.16s, 같은 3문장 병합 1회 = 4.64s (-43%)
#   · 텍스트 안의 줄바꿈 1개가 오디오를 +1.6s 늘린다
# 그래서 '문장 1개 = 합성 1회'를 '청크(=같은 문단의 짧은 문장 몇 개) = 합성 1회'로 바꾸고,
# 앞뒤 무음을 잘라내고, 청크 사이에만 일정한 쉼을 넣는다.
CHUNK_TARGET = 90       # 병합 목표 글자 수(이 근처에서 끊는다)
CHUNK_MAX = 120         # 한 청크 최대 글자 수
DIALOG_CHUNK_MAX = 60   # 대사만 이어붙일 때의 상한(톤이 균일해지는 것을 줄인다)
TRIM_LEAD_MS = 110      # 남길 앞 무음
TRIM_TAIL_MS = 110      # 남길 뒤 무음
GAP_MS = 240            # 청크 사이 쉼(트림 후 덧붙임)
TRIM_DB = -45.0         # 무음 판정 임계
FADE_MS = 8             # 재생 시작·끝 클릭 방지 페이드
COMPRESS_MIN_MS = 600   # 이보다 긴 문장 내부 침묵은
COMPRESS_KEEP_MS = 350  # 이 길이로 줄인다(호흡은 남기고 멈칫만 제거)
BUFFER_START_SEC = 30.0 # 재생을 시작하기 전에 쌓아둘 오디오 길이(초)
BUFFER_AHEAD_SEC = 45.0 # 재생 중 유지할 목표(초)
BUFFER_MAX_CHUNKS = 24  # 캐시 상한(메모리 보호)

_DIALOG_CHARS = "\"\u201c\u201d\u300c\u300d\u300e\u300f"


def is_dialog(text: str) -> bool:
    """대사 줄인가 — 대사는 감정 지시를 살리려고 병합하지 않는다."""
    t = text or ""
    return any(c in t for c in _DIALOG_CHARS)


def build_chunks(sentences: list[dict], target: int = CHUNK_TARGET,
                 max_len: int = CHUNK_MAX, use_instruct: bool = True,
                 merge_dialog: bool = True,
                 dialog_max: int = DIALOG_CHUNK_MAX) -> list[dict]:
    """문장 목록 -> 합성 단위 청크.

    병합 규칙
      · 같은 문단 안에서는 서술 문장끼리만 합친다
      · 문단이 달라도 **양쪽 다 대사면** 합친다 — 지시문이 달라도 묶는다
        (대사 한 줄은 10~15자라 호출 고정비 1.5초를 못 건져 실시간보다 느리다.
         12자 청크 = 오디오 2초·합성 3초 → 1.5배 느림. 실측)
        대신 대사 묶음은 dialog_max(60자)까지만 — 톤이 한 가지로 균일해지는 범위를 좁힌다
      · 서술↔대사가 섞이면 합치지 않는다(목소리 톤이 섞인다)
      · 청크의 instruct 는 첫 문장의 것을 쓴다

    반환: [{"i0","i1","text","instruct"}]
    """
    chunks: list[dict] = []
    buf: list[str] = []
    start = 0
    length = 0
    para = None
    instr = None
    prev_dlg = False
    limit = max_len

    def flush() -> None:
        nonlocal buf, length, instr, prev_dlg, limit
        if buf:
            chunks.append({"i0": start, "i1": start + len(buf) - 1,
                           "text": " ".join(buf),
                           "instruct": None})   # 감정 지시 제거
            buf = []
            length = 0
            instr = None
            prev_dlg = False
            limit = max_len

    for k, s in enumerate(sentences):
        text = (s.get("text") or "").strip()
        if not text:
            continue
        dlg = is_dialog(text)
        p = s.get("p")
        instr_s = s.get("instruct")
        if buf:
            if p == para:
                ok = (not dlg) and (not prev_dlg)
            else:
                ok = bool(merge_dialog and dlg and prev_dlg)
            if not ok or length >= target or length + 1 + len(text) > limit:
                flush()
        if not buf:
            start = k
            para = p
            instr = instr_s
            limit = dialog_max if dlg else max_len
        buf.append(text)
        length += (1 if length else 0) + len(text)
        prev_dlg = dlg
        if length >= target:
            flush()
    flush()
    return _coalesce(chunks)




MIN_CHUNK_CHARS = 40


def _coalesce(chunks, min_len=MIN_CHUNK_CHARS, hard_max=None):
    """짧은 잔여 청크를 이웃에 붙인다(합성 고정비 1.5초 손해 방지)."""
    if hard_max is None:
        hard_max = CHUNK_MAX + 10
    if not chunks:
        return chunks
    merged = []
    for c in [dict(x) for x in chunks]:
        if merged and len(c["text"]) < min_len and \
                len(merged[-1]["text"]) + 1 + len(c["text"]) <= hard_max:
            prev = merged[-1]
            prev["text"] = prev["text"].rstrip() + " " + c["text"].lstrip()
            prev["i1"] = c["i1"]
        else:
            merged.append(c)
    if len(merged) > 1 and len(merged[0]["text"]) < min_len:
        head, nxt = merged[0], merged[1]
        nxt["text"] = head["text"].rstrip() + " " + nxt["text"].lstrip()
        nxt["i0"] = head["i0"]
        if head.get("instruct"):
            nxt["instruct"] = head["instruct"]
        merged.pop(0)
    return merged


def _wav_rebuild(samples, sr: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(sr))
        w.writeframes(samples.tobytes())
    return buf.getvalue()


def trim_silence(wav_bytes: bytes, lead_ms: int = TRIM_LEAD_MS,
                 tail_ms: int = TRIM_TAIL_MS, thr_db: float = TRIM_DB) -> bytes:
    """합성 결과의 앞뒤 무음을 잘라낸다(실패하면 원본 그대로)."""
    import numpy as np

    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            sr = w.getframerate()
            ch = w.getnchannels()
            sw = w.getsampwidth()
            raw = w.readframes(w.getnframes())
        if sw != 2 or ch != 1:
            return wav_bytes
        a = np.frombuffer(raw, dtype=np.int16)
        if a.size == 0:
            return wav_bytes
        thr = int(32768 * (10 ** (thr_db / 20.0)))
        idx = np.where(np.abs(a.astype(np.int32)) > thr)[0]
        if idx.size == 0:
            return wav_bytes
        s0 = max(0, int(idx[0]) - int(sr * lead_ms / 1000))
        s1 = min(a.size, int(idx[-1]) + 1 + int(sr * tail_ms / 1000))
        return _wav_rebuild(a[s0:s1], sr)
    except Exception:
        return wav_bytes


def compress_silence(wav_bytes: bytes, min_ms: int = COMPRESS_MIN_MS,
                     keep_ms: int = COMPRESS_KEEP_MS, thr_db: float = TRIM_DB) -> bytes:
    """문장 안쪽의 긴 침묵을 줄인다.

    병합한 청크는 모델이 문장 경계마다 0.9~1.8초를 쉬어서, 병합만으로는 오디오가
    짧아지지 않는다(실측: 30문장에서 0.5초 초과 침묵 22개=20.9초).
    min_ms를 넘는 침묵만 keep_ms로 줄인다. 말소리는 건드리지 않는다.
    """
    import numpy as np

    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            sr = w.getframerate()
            ch = w.getnchannels()
            sw = w.getsampwidth()
            raw = w.readframes(w.getnframes())
        if sw != 2 or ch != 1:
            return wav_bytes
        a = np.frombuffer(raw, dtype=np.int16)
        if a.size == 0:
            return wav_bytes
        thr = int(32768 * (10 ** (thr_db / 20.0)))
        silent = np.abs(a.astype(np.int32)) <= thr
        if not silent.any():
            return wav_bytes
        d = np.diff(silent.astype(np.int8))
        starts = list(np.where(d == 1)[0] + 1)
        ends = list(np.where(d == -1)[0] + 1)
        if silent[0]:
            starts = [0] + starts
        if silent[-1]:
            ends = ends + [len(silent)]
        min_len = int(sr * min_ms / 1000)
        keep = int(sr * keep_ms / 1000)
        keep_mask = np.ones(a.size, dtype=bool)
        saved = 0
        for s, e in zip(starts, ends):
            ln = e - s
            if ln <= min_len:
                continue
            # 구간 끝쪽 keep 샘플만 남기고 앞부분을 잘라낸다
            keep_mask[s:e - keep] = False
            saved += ln - keep
        if saved <= 0:
            return wav_bytes
        return _wav_rebuild(a[keep_mask], sr)
    except Exception:
        return wav_bytes


def fade_and_gap(wav_bytes: bytes, fade_ms: int = FADE_MS, gap_ms: int = GAP_MS) -> bytes:
    """양끝 페이드 + 뒤에 쉼을 덧붙인다(문장 사이 호흡)."""
    import numpy as np

    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            sr = w.getframerate()
            ch = w.getnchannels()
            sw = w.getsampwidth()
            raw = w.readframes(w.getnframes())
        if sw != 2 or ch != 1:
            return wav_bytes
        a = np.frombuffer(raw, dtype=np.int16).copy()
        if a.size == 0:
            return wav_bytes
        f = max(1, int(sr * fade_ms / 1000))
        if a.size > 2 * f:
            ramp = np.linspace(0.0, 1.0, f, dtype=np.float32)
            a[:f] = (a[:f].astype(np.float32) * ramp).astype(np.int16)
            a[-f:] = (a[-f:].astype(np.float32) * ramp[::-1]).astype(np.int16)
        g = int(sr * gap_ms / 1000)
        if g > 0:
            a = np.concatenate([a, np.zeros(g, dtype=np.int16)])
        return _wav_rebuild(a, sr)
    except Exception:
        return wav_bytes


def prepare_audio(wav_bytes: bytes, speed: float = 1.0) -> bytes:
    """합성 결과 -> 낭독용 오디오(무음 트림 + 페이드 + 청크 간 쉼 + 속도)."""
    out = fade_and_gap(compress_silence(trim_silence(wav_bytes)))
    try:
        sp = float(speed or 1.0)
    except Exception:
        sp = 1.0
    if abs(sp - 1.0) >= 0.02:
        out = apply_speed(out, sp)
    return out


def speak_ready() -> bool:
    try:
        with urllib.request.urlopen("http://<GPU2080>:8791/health", timeout=3) as r:
            return bool(json.loads(r.read().decode()).get("ok"))
    except Exception:
        return False


def wait_speak(seconds: float = 300.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < seconds:
        if speak_ready():
            return True
        time.sleep(2)
    return False


def port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False
