# -*- coding: utf-8 -*-
"""StackChan 낭독 창 — 3540 음성비서 낭독창(reader_ui.py)과 같은 배치·문구.

바뀐 점(2026-12-12 2차)
  · 컨트롤 바를 정본과 동일하게:  ⏮ / ▶ 재생 → ⏸ 일시정지 → ▶ 계속 / ⏭ / 속도 / n / total
  · ⏹ 제거, 상태 문구도 정본과 동일(대기 중 / 재생 중 / 일시정지 / 끝까지 읽었습니다)
  · 시작점은 항상 본문 커서 위치(정본 규칙), ⏮⏭ 은 ±1문장
  · 속도는 서버에 전달(다음 청크부터 적용) + read\\_speed.txt 에 저장
"""
import json
import os
import shutil
import sys
import time
import tkinter as tk
import urllib.request
from tkinter import filedialog, messagebox, ttk


# 2026-12-12: exe(onedir)로 돌면 __file__ 이 _internal 안이라 READ_DIR 이
# _internal\read 가 되어, 서버가 보는 D:\Stackchan\read 와 달라져
# "파일을 추가해도 목록에 안 나오는" 증상이 있었다.
# 항상 서버와 같은 홈(STACKCHAN_HOME 또는 exe 위치)을 쓴다.
def _home() -> str:
    env = os.environ.get("STACKCHAN_HOME")
    if env:
        return env
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


BASE = _home()
READ_DIR = os.path.join(BASE, "read")
SPEED_PATH = os.path.join(READ_DIR, "_speed.txt")
CONTROL_URL = "http://127.0.0.1:8781/reader/control"
FONT = "Malgun Gothic"

BG_APP = "#15171c"
BG_PANEL = "#1e2129"
BG_ITEM = "#242833"
BG_SEL = "#2f3b52"
FG_MAIN = "#e6edf3"
FG_DIM = "#8b93a3"
ACCENT = "#4aa3ff"
BTN_BG = "#2a2f3a"
BTN_HOVER = "#343b49"
HL_BG = "#3a5580"      # 정본 하이라이트 배경
HL_FG = "#ffffff"

os.makedirs(READ_DIR, exist_ok=True)

EXTS = (".txt", ".md", ".pdf", ".docx")


def _post(payload: dict, timeout=15) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(CONTROL_URL, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace") or "{}")
    except Exception as e:
        return {"ok": False, "error": str(e)}


class ReaderWindow:
    def __init__(self, master):
        self.top = tk.Toplevel(master)
        self.top.title("문서 낭독 — 비서")
        self.top.geometry("1000x660")
        self.top.configure(bg=BG_APP)
        # 2026-12-12: 2080 은 모니터가 하나뿐이라 항상위 창이 불편하다(다른 창을 가림).
        # 일반 창으로 두고, 트레이에서 열 때만 lift() 로 앞에 올린다.
        self.top.attributes("-topmost", False)
        self.top.protocol("WM_DELETE_WINDOW", self.close)
        self._polling = True
        self._hl_queue = []
        self._hl_delay = 0.3       # 서버가 '재생 위치'를 알려주므로 짧게
        self._total = 0
        self._idx = 0
        self._state = "idle"
        self._last_state = "idle"
        self._buffered = 0.0
        self._start_sec = 30.0
        self._name = ""
        self._offsets = []

        pane = tk.PanedWindow(self.top, orient="horizontal", sashwidth=6, bg=BG_APP, bd=0)
        pane.pack(fill="both", expand=True, padx=10, pady=(10, 4))

        # ── 좌: 문서 목록 ────────────────────────────────────────
        left = tk.Frame(pane, bg=BG_PANEL)
        pane.add(left, minsize=250, width=280)
        tk.Label(left, text="문서 목록", anchor="w", bg=BG_PANEL, fg=FG_MAIN,
                 font=(FONT, 10, "bold")).pack(fill="x", padx=10, pady=(10, 4))

        self.listbox = tk.Listbox(left, font=(FONT, 10), activestyle="none",
                                  bg=BG_ITEM, fg="#cfd3db", bd=0, highlightthickness=0,
                                  selectbackground=BG_SEL, selectforeground="white")
        self.listbox.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        self.listbox.bind("<<ListboxSelect>>", lambda e: self.on_select())

        lb = tk.Frame(left, bg=BG_PANEL)
        lb.pack(fill="x", padx=10, pady=(0, 10))
        _btn = dict(bd=0, relief="flat", bg=BTN_BG, fg="#dfe3ea", font=(FONT, 10),
                    activebackground=BTN_HOVER, activeforeground="#ffffff",
                    highlightthickness=0, pady=6, cursor="hand2")
        self.add_btn = tk.Button(lb, text="＋ 파일 추가", command=self.add_files, **_btn)
        self.add_btn.pack(fill="x", pady=(0, 4))
        self.del_btn = tk.Button(lb, text="목록에서 빼기", command=self.remove_selected, **_btn)
        self.del_btn.pack(fill="x")
        tk.Label(left, text="파일을 이 창에 끌어다 놓아도 됩니다", anchor="w",
                 bg=BG_PANEL, fg=FG_DIM, font=(FONT, 9)).pack(fill="x", padx=10, pady=(6, 10))

        # ── 우: 본문 + 컨트롤 바 ─────────────────────────────────
        right = tk.Frame(pane, bg=BG_PANEL)
        pane.add(right, minsize=420)
        self.title_lbl = tk.Label(right, text="문서를 선택하세요", anchor="w", bg=BG_PANEL,
                                  fg=FG_MAIN, font=(FONT, 11, "bold"))
        self.title_lbl.pack(fill="x", padx=10, pady=(10, 4))

        wrap_frame = tk.Frame(right, bg=BG_PANEL)
        wrap_frame.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        self.body = tk.Text(wrap_frame, wrap="char", font=(FONT, 10),
                            bg="#101216", fg=FG_MAIN, insertbackground=FG_MAIN, bd=0,
                            highlightthickness=0, padx=10, pady=8, selectbackground=BG_SEL)
        sb = tk.Scrollbar(wrap_frame, command=self.body.yview, bg=BG_PANEL, bd=0,
                          highlightthickness=0, troughcolor=BG_ITEM)
        sb.pack(side="right", fill="y")
        self.body.pack(side="left", fill="both", expand=True)
        self.body.configure(yscrollcommand=sb.set)

        bar = tk.Frame(right, bg=BG_PANEL)
        bar.pack(fill="x", padx=10, pady=(0, 8))
        _cbtn = dict(bd=0, relief="flat", bg=BTN_BG, fg="#dfe3ea", font=(FONT, 11),
                     activebackground=BTN_HOVER, activeforeground="#ffffff",
                     highlightthickness=0, cursor="hand2", height=1, width=3)
        self.prev_btn = tk.Button(bar, text="⏮", command=lambda: self.jump(-1), **_cbtn)
        self.prev_btn.pack(side="left")
        self.play_btn = tk.Button(bar, text="▶  재생", width=11, bg=ACCENT, fg="#0b1017",
                                  bd=0, relief="flat", font=(FONT, 10, "bold"),
                                  activebackground="#6fb6ff", activeforeground="#0b1017",
                                  highlightthickness=0, cursor="hand2", pady=4,
                                  command=self.toggle_play)
        self.play_btn.pack(side="left", padx=6)
        self.next_btn = tk.Button(bar, text="⏭", command=lambda: self.jump(+1), **_cbtn)
        self.next_btn.pack(side="left")

        tk.Label(bar, text="속도", bg=BG_PANEL, fg=FG_DIM,
                 font=(FONT, 9)).pack(side="left", padx=(14, 4))
        self.speed = ttk.Combobox(bar, width=6, state="readonly",
                                  values=["0.8×", "1.0×", "1.2×", "1.5×", "2.0×"])
        self._apply_saved_speed()
        self.speed.bind("<<ComboboxSelected>>", lambda e: self.on_speed())
        self.speed.pack(side="left")

        self.progress = tk.Label(bar, text="—", anchor="e", bg=BG_PANEL, fg=FG_MAIN,
                                 font=(FONT, 9))
        self.progress.pack(side="right")

        self.status = tk.Label(self.top, text="대기 중", anchor="w", bg=BG_APP, fg=FG_DIM,
                               font=(FONT, 9))
        self.status.pack(fill="x", padx=12, pady=(0, 8))

        self.body.bind("<Button-1>", self._on_body_click)
        self._enable_drop()
        self.refresh()
        self.top.after(700, self.poll_status)
        self.top.after(250, self.apply_delayed)

    # ---------------------------------------------------------------- 속도
    def _apply_saved_speed(self) -> None:
        v = 1.0
        try:
            with open(SPEED_PATH, "r", encoding="utf-8") as f:
                v = float(f.read().strip())
        except Exception:
            v = 1.0
        vals = [0.8, 1.0, 1.2, 1.5, 2.0]
        best = min(range(len(vals)), key=lambda i: abs(vals[i] - v))
        self.speed.current(best)

    def speed_value(self) -> float:
        try:
            return float(str(self.speed.get()).replace("×", "").strip())
        except Exception:
            return 1.0

    def on_speed(self) -> None:
        v = self.speed_value()
        try:
            with open(SPEED_PATH, "w", encoding="utf-8") as f:
                f.write(str(v))
        except Exception:
            pass
        _post({"action": "speed", "speed": v})
        self.status.config(text="속도 %s× — 다음 문장부터 적용" % self.speed.get())

    # ---------------------------------------------------------------- 드롭
    def _enable_drop(self):
        for widget in (self.listbox, self.body, self.top):
            try:
                from tkinterdnd2 import DND_FILES

                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self._on_drop)
            except Exception:
                pass

    def _on_drop(self, event):
        try:
            paths = self.top.tk.splitlist(event.data)
        except Exception:
            paths = [event.data]
        self._import(paths)

    def _import(self, paths):
        added = 0
        for src in paths:
            src = str(src).strip("{}")
            if not os.path.isfile(src):
                continue
            if os.path.splitext(src)[1].lower() not in EXTS:
                continue
            dst = os.path.join(READ_DIR, os.path.basename(src))
            try:
                if os.path.abspath(src) != os.path.abspath(dst):
                    shutil.copy2(src, dst)
                added += 1
            except Exception as e:
                messagebox.showerror("복사 실패", "%s\n%s" % (src, e))
        self.refresh()
        self.status.config(text=("%d개 추가됨" % added) if added else "추가된 파일 없음")

    def add_files(self):
        paths = filedialog.askopenfilenames(
            title="낭독할 문서 선택",
            filetypes=[("문서", "*.txt *.md *.pdf *.docx"), ("모든 파일", "*.*")],
        )
        if paths:
            self._import(list(paths))

    def remove_selected(self):
        name = self.selected()
        if not name:
            return
        if not messagebox.askyesno(
            "빼기",
            "'%s' 를 목록에서 뺄까?\n\n파일은 read\\_trash 로 이동합니다(복구 가능)." % name,
        ):
            return
        r = _post({"action": "delete", "file": name}, timeout=20)
        if not r.get("ok"):
            messagebox.showerror("삭제 실패", str(r.get("error") or "알 수 없는 오류"))
            return
        self.refresh()
        self.status.config(text="목록에서 뺐습니다(read\\_trash 로 이동)")

    def selected(self) -> str:
        sel = self.listbox.curselection()
        if not sel:
            return ""
        label = self.listbox.get(sel[0])
        return label.split("  ·  ")[0].strip()

    def refresh(self):
        keep = self.selected()
        self.listbox.delete(0, tk.END)
        r = _post({"action": "list"}, timeout=20)
        files = r.get("files") or []
        names = []
        if isinstance(files, list):
            for it in files:
                if isinstance(it, dict):
                    name = it.get("name", "")
                    paras = int(it.get("paragraphs") or 0)
                    idx = int(it.get("idx") or 0)
                    pct = int(idx * 100 / max(paras, 1))
                    self.listbox.insert(tk.END, "%s  ·  %d%%  ·  %d문장" % (name, pct, paras))
                    names.append(name)
                else:
                    self.listbox.insert(tk.END, str(it))
                    names.append(str(it))
        for i, n in enumerate(names):
            if n == keep:
                self.listbox.selection_set(i)
                break

    def on_select(self):
        name = self.selected()
        if not name:
            return
        self._name = name
        self.title_lbl.config(text=name)
        r = _post({"action": "preview", "file": name}, timeout=25)
        self.body.delete("1.0", tk.END)
        if r.get("ok"):
            self._total = int(r.get("paragraphs", 0))
            self._idx = int(r.get("idx", 0))
            self.body.insert("1.0", r.get("text", ""))
            self.build_index()
            self.progress.config(text="%d / %d" % (self._idx + 1, self._total))
            self.highlight(self._idx)
            pct = int(self._idx * 100 / max(self._total, 1))
            self.status.config(text=("%d%% 지점부터 이어읽기 준비됨" % pct) if self._idx
                               else "처음부터 읽기 준비됨")
        else:
            self.body.insert("1.0", "(미리보기 실패: %s)" % r.get("error", "?"))
            self._offsets = []

    # ---------------------------------------------------------------- 위치
    def build_index(self):
        """본문(문장을 \n\n 로 이어 붙임)에서 각 문장의 시작 문자 위치."""
        try:
            data = self.body.get("1.0", "end-1c")
        except Exception:
            data = ""
        self._offsets = []
        pos = 0
        for chunk in data.split("\n\n"):
            self._offsets.append(pos)
            pos += len(chunk) + 2

    def cursor_sentence(self) -> int:
        """본문 커서가 놓인 문장 인덱스(정본의 시작점 규칙)."""
        if not self._offsets:
            return 0
        try:
            pos = int(self.body.count("1.0", "insert", "chars")[0])
        except Exception:
            return self._idx
        cur = 0
        for i, off in enumerate(self._offsets):
            if pos >= off:
                cur = i
            else:
                break
        return max(0, min(cur, max(0, self._total - 1)))

    def highlight_later(self, idx):
        """폴링 값이 튀지 않게 아주 짧은 지연 큐에 넣는다."""
        try:
            idx = int(idx or 0)
        except Exception:
            return
        if not self._hl_queue or self._hl_queue[-1][1] != idx:
            self._hl_queue.append((time.time(), idx))

    def apply_delayed(self):
        now = time.time()
        while self._hl_queue and now - self._hl_queue[0][0] >= self._hl_delay:
            _, i = self._hl_queue.pop(0)
            self.highlight(i)
        try:
            self.top.after(250, self.apply_delayed)
        except Exception:
            pass

    def highlight(self, idx):
        """현재 읽는 문장을 정본과 같은 색으로 칠하고 스크롤한다."""
        try:
            idx = int(idx or 0)
        except Exception:
            return
        if not self._offsets or idx < 0 or idx >= len(self._offsets):
            return
        try:
            start = self._offsets[idx]
            end = self._offsets[idx + 1] - 2 if idx + 1 < len(self._offsets) else None
            self.body.tag_remove("cur", "1.0", tk.END)
            i1 = "1.0+%dc" % start
            i2 = ("1.0+%dc" % end) if end and end > start else ("%s lineend+1c" % i1)
            self.body.tag_add("cur", i1, i2)
            self.body.tag_config("cur", background=HL_BG, foreground=HL_FG)
            self.body.mark_set("insert", i1)
            self.body.see(i1)
        except Exception:
            pass

    # ---------------------------------------------------------------- 재생
    def set_play_button(self, state):
        try:
            if state in ("preparing", "playing"):
                self.play_btn.config(text="⏸  일시정지", bg="#f59e0b", fg="#111111",
                                     activebackground="#fbbf24")
            elif state == "paused":
                self.play_btn.config(text="▶  계속", bg=ACCENT, fg="#0b1017",
                                     activebackground="#6fb6ff")
            else:
                self.play_btn.config(text="▶  재생", bg=ACCENT, fg="#0b1017",
                                     activebackground="#6fb6ff")
        except Exception:
            pass

    def _playing(self) -> bool:
        return self._state in ("preparing", "playing", "paused")

    def play_from_cursor(self):
        name = self.selected() or self._name
        if not name:
            self.status.config(text="먼저 문서를 추가/선택하세요")
            return
        start = self.cursor_sentence()
        r = _post({"action": "play", "file": name, "offset": start,
                   "speed": self.speed_value()})
        if not r.get("ok"):
            self.status.config(text="재생 실패: %s (서버가 켜져 있나?)" % (r.get("error") or "?"))
            return
        self._name = name
        self._total = int(r.get("total", self._total) or self._total)
        self._idx = int(r.get("offset", start))
        self._state = "preparing"
        self.progress.config(text="%d / %d" % (self._idx + 1, self._total))
        self.status.config(text="재생 중")
        self.set_play_button("preparing")

    def toggle_play(self):
        if self._state in ("preparing", "playing"):
            r = _post({"action": "pause"})
            self._state = "paused"
            self.status.config(text="일시정지" if r.get("ok") else "일시정지 실패")
            self.set_play_button("paused")
            return
        if self._state == "paused":
            # 정본 규칙: 일시정지 중에 본문 커서를 옮겼으면 저장 위치를 무시하고
            # '그 문장'부터 새로 시작한다. 그대로면 이어서 재생.
            want = self.cursor_sentence()
            if want != self._idx:
                self.status.config(text="%d문장부터 새로 시작" % (want + 1))
                self.play_from_cursor()
                return
            r = _post({"action": "resume"})
            if r.get("ok"):
                self._state = "preparing"
                self.status.config(text="재생 중")
                self.set_play_button("preparing")
            else:
                self.status.config(text="재개 실패: %s" % (r.get("error") or "?"))
            return
        self.play_from_cursor()

    def _on_body_click(self, event):
        """일시정지 중에 본문을 클릭하면 그 문장으로 하이라이트를 옮긴다(그 자리부터 재생)."""
        if self._state != "paused":
            return
        try:
            self.top.after(10, lambda: self.highlight(self.cursor_sentence()))
        except Exception:
            pass

    def jump(self, delta: int):
        if not self._total:
            return
        cur = self.cursor_sentence() if not self._playing() else self._idx
        want = max(0, min(self._total - 1, cur + delta))
        if self._playing():
            r = _post({"action": "play", "file": self.selected() or self._name,
                       "offset": want, "speed": self.speed_value()})
            if r.get("ok"):
                self._idx = int(r.get("offset", want))
                self._state = "preparing"
                self.progress.config(text="%d / %d" % (self._idx + 1, self._total))
                self.status.config(text="%d문장부터 다시" % (self._idx + 1))
                self.set_play_button("preparing")
            else:
                self.status.config(text="이동 실패: %s" % (r.get("error") or "?"))
            return
        # 재생 중이 아니면 하이라이트/커서만 옮긴다(정본과 동일)
        self._idx = want
        self.progress.config(text="%d / %d" % (want + 1, self._total))
        self.highlight(want)

    # ---------------------------------------------------------------- 폴링
    def poll_status(self):
        if not self._polling:
            return
        try:
            r = _post({"action": "status"}, timeout=3)
            if r.get("ok"):
                self._state = r.get("state") or ("paused" if r.get("paused") else "idle")
                self._idx = int(r.get("idx", self._idx))
                self._total = int(r.get("total", self._total)) or self._total
                self._buffered = float(r.get("buffered") or 0.0)
                self._start_sec = float(r.get("start_sec") or 30.0)
                self.progress.config(text="%d / %d" % (self._idx + 1, self._total))
                # 상태가 바뀔 때만 문구를 갈아끼운다 — 0.7초마다 덮어쓰면
                # "N% 지점부터 이어읽기 준비됨" 같은 안내가 사라진다.
                changed = self._state != self._last_state
                self._last_state = self._state
                txt = None
                if self._state == "preparing":
                    txt = "준비 중 %d초 / %d초" % (int(self._buffered), int(self._start_sec))
                elif self._state == "playing":
                    txt = "재생 중 — %s" % r.get("file", "")
                    self.highlight_later(self._idx)
                elif self._state == "paused":
                    txt = "일시정지 — %s (문장 %d)" % (r.get("file", ""), self._idx + 1)
                elif self._state == "done":
                    txt = "끝까지 읽었습니다"
                elif changed:
                    txt = "대기 중"
                if txt:
                    self.status.config(text=txt)
                self.set_play_button(self._state)
        except Exception:
            pass
        try:
            self.top.after(700, self.poll_status)
        except Exception:
            pass

    def alive(self):
        try:
            return bool(self.top.winfo_exists())
        except Exception:
            return False

    def show(self):
        self.top.deiconify()
        self.top.lift()

    def close(self):
        """창을 닫으면 낭독도 끝낸다 — 로봇이 Speaking 에 남지 않게 stop 을 보낸다."""
        self._polling = False
        try:
            _post({"action": "stop"}, timeout=3)
        except Exception:
            pass
        self.top.destroy()
