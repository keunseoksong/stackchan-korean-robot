# -*- coding: utf-8 -*-
"""문서 낭독기 창 v3 — 드래그&드롭(자식 위젯 가로채기 차단) + 실제 다운로드 폴더 + 전체 파일 표시."""
from __future__ import annotations

import os
import threading
import time

import soundcard as sc
from PySide6.QtCore import QCoreApplication, QEvent, QLibraryInfo, QObject, QThread, Qt, QTranslator, Signal
from PySide6.QtGui import QColor, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel,
    QListWidget, QListWidgetItem, QPushButton, QTextEdit, QVBoxLayout,
)

import reader

DARK = """
QDialog { background: #1b1d22; }
QLabel { color: #d8dbe2; }
QListWidget { background: #20232a; color: #cfd3db; border: 1px solid #333844; border-radius: 6px; }
QListWidget::item { padding: 6px 8px; }
QListWidget::item:selected { background: #2f3b52; color: #ffffff; }
QTextEdit { background: #20232a; color: #cfd3db; border: 1px solid #333844; border-radius: 6px;
            selection-background-color: #3a4a66; }
QPushButton { background: #2a2f3a; color: #dfe3ea; border: 1px solid #3a4150;
              border-radius: 6px; padding: 6px 12px; }
QPushButton:hover { background: #343b49; }
QPushButton:disabled { color: #6b7280; border-color: #2c313b; }
QCheckBox { color: #cfd3db; }
QCheckBox::indicator { width: 14px; height: 14px; border: 1px solid #5a6272;
                       border-radius: 3px; background: #23262d; }
QCheckBox::indicator:checked { background: #4aa3ff; border-color: #4aa3ff; }
"""


def _downloads_dir() -> str:
    """실제 '다운로드' 폴더(리디렉션 반영). 없으면 홈."""
    try:
        import winreg

        key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            v, _ = winreg.QueryValueEx(k, "{374DE290-123F-4565-9164-39C4925E467B}")
        if v and os.path.isdir(v):
            return v
    except Exception:
        pass
    home = os.path.expanduser("~")
    p = os.path.join(home, "Downloads")
    return p if os.path.isdir(p) else home


class _DropFilter(QObject):
    """자식 위젯(QTextEdit/QListWidget)이 파일 드롭을 먹어버리는 것을 막는다."""

    def __init__(self, win: "ReaderWindow"):
        super().__init__(win)
        self.win = win

    def eventFilter(self, obj, ev):  # noqa: N802
        t = ev.type()
        if t in (QEvent.DragEnter, QEvent.DragMove, QEvent.Drop):
            md = ev.mimeData()
            if md is not None and md.hasUrls():
                if t == QEvent.DragEnter:
                    self.win.dragEnterEvent(ev)
                elif t == QEvent.Drop:
                    self.win.dropEvent(ev)
                return True
        return super().eventFilter(obj, ev)


class Player(QThread):
    """청크 단위 합성·재생 + 초(秒) 단위 버퍼.

    · 합성은 /speak 1회당 고정비가 약 1.5초라, 22자 미만 청크는 실시간보다 느리다.
      그래서 재생 전에 buffer_start 초를 미리 쌓고, 재생 중에는 buffer_ahead 초를 유지한다.
    · 버퍼가 비어 기다린 사건은 logs\reader_perf.log 에 UNDERRUN 으로 남긴다(귀로 말고 수치로 확인).
    · 하이라이트는 원래 문장 단위를 유지한다(청크 재생 중 글자 수 비례).
    """

    sig_idx = Signal(int)
    sig_state = Signal(str)
    sig_err = Signal(str)

    def __init__(self, slug: str, sentences: list[dict], use_instruct: bool = True,
                 start_idx: int = 0, speed: float = 1.0, parent=None):
        super().__init__(parent)
        self.slug = slug
        self.sentences = sentences
        self.use_instruct = use_instruct
        self.speed = max(0.6, min(2.2, float(speed or 1.0)))
        self.chunks = reader.build_chunks(sentences, use_instruct=use_instruct)
        self.ci = 0
        self.i = max(0, int(start_idx))
        for k, c in enumerate(self.chunks):
            if c["i0"] <= self.i <= c["i1"]:
                self.ci = k
                break
        self.buffer_start = float(getattr(reader, "BUFFER_START_SEC", 14.0))
        self.buffer_ahead = float(getattr(reader, "BUFFER_AHEAD_SEC", 24.0))
        self.buffer_max = int(getattr(reader, "BUFFER_MAX_CHUNKS", 12))
        self._run = True
        self._paused = False
        self._cache: dict[int, bytes] = {}
        self._durs: dict[int, float] = {}
        self._walls: dict[int, float] = {}
        self._cv = threading.Condition()

    def _ahead(self) -> float:
        return float(sum(self._durs.get(k, 0.0) for k in self._cache))

    def _pending(self) -> list[int]:
        return [k for k in range(self.ci, min(len(self.chunks), self.ci + self.buffer_max))
                if k not in self._cache]

    def _perf(self, line: str) -> None:
        try:
            d = os.path.join(reader.ROOT, "logs")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "reader_perf.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def pause(self, on: bool = True) -> None:
        self._paused = on
        with self._cv:
            self._cv.notify_all()

    def stop(self) -> None:
        self._run = False
        with self._cv:
            self._cv.notify_all()

    def _fetch(self, ci: int) -> None:
        c = self.chunks[ci]
        t0 = time.time()
        try:
            data = reader.speak(c["text"], c.get("instruct"))
            data = reader.prepare_audio(data, self.speed)
        except Exception as exc:  # noqa: BLE001
            self._perf("FETCH-FAIL ci=%d %r" % (ci, exc))
            self.sig_err.emit(f"합성 실패: {exc}")
            return
        wall = time.time() - t0
        try:
            a, sr = reader.read_wav(data)
            dur = float(len(a)) / float(sr or 1)
        except Exception:
            dur = 0.0
        with self._cv:
            if ci >= self.ci:          # 이미 지나간 청크의 낡은 결과는 버린다(중복·버퍼 부풀림 방지)
                self._cache[ci] = data
                self._durs[ci] = dur
                self._walls[ci] = wall
            self._cv.notify_all()

    def _emit_timed(self, c: dict, dur: float) -> None:
        """청크가 재생되는 동안 원래 문장 단위로 하이라이트를 넘긴다."""
        ks = list(range(c["i0"], c["i1"] + 1))[1:]
        if not ks or dur <= 0:
            return
        total = sum(max(1, len(self.sentences[k].get("text") or ""))
                    for k in range(c["i0"], c["i1"] + 1))
        for k in ks:
            prev = max(1, len(self.sentences[k - 1].get("text") or ""))
            t_end = time.time() + dur * prev / float(total)
            while self._run and not self._paused and time.time() < t_end:
                time.sleep(0.05)
            if not self._run or self._paused:
                return
            self.i = k
            self.sig_idx.emit(k)
            reader.save_state(self.slug, k)

    def run(self) -> None:
        threading.Thread(target=self._producer, name="reader-prefetch", daemon=True).start()

        # ---- 시작 버퍼: 첫 멈칫을 '재생 전'으로 몰아넣는다
        shown = -1
        with self._cv:
            deadline = time.time() + 180
            while (self._run and self._ahead() < self.buffer_start
                   and self._pending() and time.time() < deadline):
                cur = int(self._ahead())
                if cur != shown:
                    shown = cur
                    self.sig_state.emit(f"준비 중 {cur}초 / {self.buffer_start:.0f}초")
                self._cv.wait(0.3)
            if not self._run:
                self.sig_state.emit("stopped")
                return

        sp = sc.default_speaker()
        n = len(self.chunks)
        pl = None
        pl_sr = 0
        try:
            while self._run and self.ci < n:
                while self._run and self._paused:
                    time.sleep(0.1)
                wait0 = time.time()
                with self._cv:
                    deadline = time.time() + 300
                    while self._run and self.ci not in self._cache and time.time() < deadline:
                        self._cv.wait(0.5)
                    if not self._run:
                        break
                    cur = self.ci
                    data = self._cache.pop(cur, None)
                    dur = float(self._durs.pop(cur, 0.0))
                    wall = float(self._walls.pop(cur, 0.0))
                    # ★ ci 를 재생 전에 전진시킨다.
                    #   play() 가 끝난 뒤 올리면 그 20여 초 동안 producer 가 같은 청크를
                    #   pending 으로 보고 다시 합성해 낡은 항목이 쌓이고, 양쪽이 서로를
                    #   기다리는 데드락(PROD full + 소비자 대기)이 된다.
                    if data is not None:
                        self.ci = cur + 1
                    self._cv.notify_all()
                waited = time.time() - wait0
                if data is None:
                    self.sig_err.emit("합성 대기 시간 초과")
                    break

                c = self.chunks[cur]
                self._perf("ci=%d i0=%d i1=%d chars=%d audio=%.1fs synth=%.1fs wait=%.2fs ahead=%.1fs %s"
                           % (cur, c["i0"], c["i1"], len(c["text"]), dur, wall, waited,
                              self._ahead(), "UNDERRUN" if waited > 0.3 else "ok"))
                self.i = c["i0"]
                self.sig_idx.emit(c["i0"])
                reader.save_state(self.slug, c["i0"])
                try:
                    a, sr = reader.read_wav(data)
                    # 스트림은 한 번 열고 계속 쓴다(문장마다 열고 닫으면 경계마다 끊긴다)
                    if pl is None or sr != pl_sr:
                        if pl is not None:
                            try:
                                pl.__exit__(None, None, None)
                            except Exception:
                                pass
                        pl = sp.player(samplerate=sr, channels=1)
                        pl.__enter__()
                        pl_sr = sr
                    d = float(len(a)) / float(sr or 1)
                    threading.Thread(target=self._emit_timed, args=(c, d),
                                     name="reader-subidx", daemon=True).start()
                    pl.play(a)
                except Exception as exc:  # noqa: BLE001
                    self.sig_err.emit(f"재생 실패: {exc}")
                    break
                # ci 는 위에서(재생 전에) 이미 전진시켰다 — 여기서 또 올리면 청크를 건너뛴다
        finally:
            if pl is not None:
                try:
                    pl.__exit__(None, None, None)
                except Exception:
                    pass

        self.sig_state.emit("done" if self._run else "stopped")

    def _producer(self) -> None:
        tick = 0
        while self._run:
            try:
                if self._paused:
                    time.sleep(0.2)
                    tick += 1
                    if tick % 100 == 0:
                        self._perf("PROD paused ci=%d ahead=%.1f" % (self.ci, self._ahead()))
                    continue
                if self._ahead() >= self.buffer_ahead:
                    time.sleep(0.15)
                    tick += 1
                    if tick % 200 == 0:
                        self._perf("PROD full ci=%d ahead=%.1f cache=%d keys=%s" % (
                            self.ci, self._ahead(), len(self._cache), sorted(self._cache)))
                    continue
                pending = self._pending()
                if not pending:
                    time.sleep(0.15)
                    continue
                self._perf("PROD fetch ci=%d n=%d ahead=%.1f" % (pending[0], len(pending), self._ahead()))
                self._fetch(pending[0])
            except Exception as exc:  # noqa: BLE001
                self._perf("PROD-ERR %r" % (exc,))
                time.sleep(0.3)
        self._perf("PROD exit run=%s ci=%d" % (self._run, self.ci))


class Adder(QThread):
    sig_done = Signal(dict)
    sig_err = Signal(str)

    def __init__(self, path: str, parent=None):
        super().__init__(parent)
        self.path = path

    def run(self) -> None:
        try:
            self.sig_done.emit(reader.add_document(self.path, tag=True))
        except Exception as exc:  # noqa: BLE001
            self.sig_err.emit(f"{os.path.basename(self.path)}: {exc}")


class ReaderWindow(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("문서 낭독기 — 비서")
        self.setStyleSheet(DARK)
        self.resize(880, 600)
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.setAcceptDrops(True)

        self.docs: list[dict] = []
        self.cur_slug: str | None = None
        self.sentences: list[dict] = []
        self.player: Player | None = None
        self._queue: list[str] = []
        self._adder: Adder | None = None
        self._tr_ko: QTranslator | None = None

        self._install_ko()

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        body = QHBoxLayout()

        left = QVBoxLayout()
        self.list = QListWidget()
        self.list.setFixedWidth(240)
        self.list.setSelectionMode(QAbstractItemView.SingleSelection)
        left.addWidget(QLabel("문서 목록"))
        left.addWidget(self.list, 1)
        self.btn_add = QPushButton("＋ 파일 추가")
        self.btn_add.clicked.connect(self.choose_files)
        self.btn_del = QPushButton("목록에서 빼기")
        self.btn_del.clicked.connect(self.remove_selected)
        left.addWidget(self.btn_add)
        left.addWidget(self.btn_del)
        hint = QLabel("파일을 이 창에 끌어다 놓아도 됩니다")
        hint.setStyleSheet("color: #6f7686; font-size: 11px;")
        left.addWidget(hint)
        body.addLayout(left)

        right = QVBoxLayout()
        self.title = QLabel("문서를 선택하세요")
        self.title.setStyleSheet("font-size: 14px; font-weight: 600; color: #e8ebf1;")
        self.text = QTextEdit()
        self.text.setReadOnly(True)
        self.text.setLineWrapMode(QTextEdit.WidgetWidth)
        right.addWidget(self.title)
        right.addWidget(self.text, 1)

        bar = QHBoxLayout()
        self.btn_prev = QPushButton("⏮")
        self.btn_play = QPushButton("▶  재생")
        self.btn_next = QPushButton("⏭")
        self.lbl_pos = QLabel("—")
        for w in (self.btn_prev, self.btn_play, self.btn_next):
            w.setFixedHeight(32)
        bar.addWidget(self.btn_prev)
        bar.addWidget(self.btn_play)
        bar.addWidget(self.btn_next)
        bar.addSpacing(12)
        bar.addSpacing(12)
        bar.addWidget(QLabel("속도"))
        self.cmb_speed = QComboBox()
        for _lbl, _val in (("0.8×", 0.8), ("1.0×", 1.0), ("1.2×", 1.2), ("1.5×", 1.5), ("2.0×", 2.0)):
            self.cmb_speed.addItem(_lbl, _val)
        self.cmb_speed.currentIndexChanged.connect(self._on_speed)
        bar.addWidget(self.cmb_speed)
        bar.addStretch(1)
        bar.addWidget(self.lbl_pos)
        right.addLayout(bar)
        body.addLayout(right, 1)
        root.addLayout(body)

        self.status = QLabel("대기 중")
        self.status.setStyleSheet("color: #8b93a3;")
        root.addWidget(self.status)

        self.btn_play.clicked.connect(lambda: self.toggle_play())
        self.btn_prev.clicked.connect(lambda: self.jump(-1))
        self.btn_next.clicked.connect(lambda: self.jump(+1))
        self.list.itemClicked.connect(lambda *_: self.load_selected())

        # 드롭을 자식이 먹지 못하게 필터 + 자체 acceptDrops 해제
        self._dropf = _DropFilter(self)
        for w in (self, self.text, self.text.viewport(), self.list, self.list.viewport()):
            try:
                w.setAcceptDrops(False)
                w.installEventFilter(self._dropf)
            except Exception:
                pass
        self.setAcceptDrops(True)

        self.reload_docs()
        try:
            self.cmb_speed.setCurrentIndex(self._speed_index())
        except Exception:
            pass

    # ---------------------------------------------------------------- 속도
    def _speed_file(self) -> str:
        return os.path.join(reader.LIB, "_speed.txt")

    def speed_value(self) -> float:
        try:
            return float(self.cmb_speed.currentData() or 1.0)
        except Exception:
            return 1.0

    def _speed_index(self) -> int:
        try:
            v = float(open(self._speed_file(), encoding="utf-8").read().strip())
        except Exception:
            v = 1.0
        best, bi = 9.9, 1
        for i in range(self.cmb_speed.count()):
            if abs(float(self.cmb_speed.itemData(i)) - v) < best:
                best = abs(float(self.cmb_speed.itemData(i)) - v)
                bi = i
        return bi

    def _on_speed(self, *_args) -> None:
        v = self.speed_value()
        try:
            os.makedirs(reader.LIB, exist_ok=True)
            open(self._speed_file(), "w", encoding="utf-8").write(str(v))
        except Exception:
            pass
        p = getattr(self, "player", None)
        if p is not None and p.isRunning():
            p.speed = v
            self.status.setText(f"속도 {v}× — 다음 문장부터 적용")

    # ---------------------------------------------------------------- 번역/경로
    def _install_ko(self) -> None:
        app = QCoreApplication.instance()
        if app is None:
            return
        try:
            tr = QTranslator()
            cands = [
                os.path.join(QLibraryInfo.path(QLibraryInfo.TranslationsPath), "qtbase_ko.qm"),
                os.path.join(reader.ROOT, "_internal", "PySide6", "translations", "qtbase_ko.qm"),
            ]
            for c in cands:
                if os.path.isfile(c) and tr.load(c):
                    app.installTranslator(tr)
                    self._tr_ko = tr
                    break
        except Exception:
            pass

    def _last_dir_file(self) -> str:
        return os.path.join(reader.LIB, "_lastdir.txt")

    def _start_dir(self) -> str:
        p = self._last_dir_file()
        if os.path.isfile(p):
            try:
                d = open(p, encoding="utf-8").read().strip()
                if d and os.path.isdir(d):
                    return d
            except Exception:
                pass
        return _downloads_dir()

    def _remember_dir(self, d: str) -> None:
        try:
            os.makedirs(reader.LIB, exist_ok=True)
            open(self._last_dir_file(), "w", encoding="utf-8").write(d)
        except Exception:
            pass

    # ---------------------------------------------------------------- 드래그&드롭
    def dragEnterEvent(self, e) -> None:  # noqa: N802
        if e.mimeData() is not None and e.mimeData().hasUrls():
            e.acceptProposedAction()
            self.status.setText("놓으면 추가합니다")
        else:
            e.ignore()

    def dragMoveEvent(self, e) -> None:  # noqa: N802
        if e.mimeData() is not None and e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e) -> None:  # noqa: N802
        paths = []
        for u in (e.mimeData().urls() if e.mimeData() else []):
            p = u.toLocalFile()
            if p and os.path.isfile(p):
                paths.append(p)
        if paths:
            self.enqueue(paths)
            e.acceptProposedAction()
        else:
            self.status.setText("파일이 아닙니다")

    # ---------------------------------------------------------------- 목록
    def reload_docs(self) -> None:
        keep = self.cur_slug
        self.docs = reader.list_documents()
        self.list.clear()
        for d in self.docs:
            tag = "" if d.get("tagged") else " (태깅없음)"
            item = QListWidgetItem(f"{d['title']}{tag}\n{d['percent']}% · {d['sentences']}문장")
            item.setData(Qt.UserRole, d["slug"])
            self.list.addItem(item)
            if keep and d["slug"] == keep:
                self.list.setCurrentItem(item)

    def load_selected(self, slug: str | None = None) -> None:
        if slug is None:
            it = self.list.currentItem()
            if not it:
                return
            slug = it.data(Qt.UserRole)
        meta = next((d for d in self.docs if d["slug"] == slug), None)
        if not meta:
            return
        self.stop_play(silent=True)
        self.cur_slug = slug
        self._hl_block = None
        self.sentences = (reader.load_script(slug).get("sentences") or [])
        self.title.setText(meta["title"])
        self.text.setPlainText("\n".join(s.get("text", "") for s in self.sentences))
        idx = min(int(meta.get("idx") or 0), max(0, len(self.sentences) - 1))
        self.highlight(idx)
        self.lbl_pos.setText(f"{idx + 1} / {len(self.sentences)}")
        self.status.setText(f"{meta['percent']}% 지점부터 이어읽기 준비됨")

    def remove_selected(self) -> None:
        it = self.list.currentItem()
        if not it:
            return
        reader.remove_document(it.data(Qt.UserRole))
        self.cur_slug = None
        self.text.clear()
        self.reload_docs()
        self.status.setText("목록에서 뺐습니다(library\\_trash 로 이동)")

    # ---------------------------------------------------------------- 파일 추가
    def choose_files(self) -> None:
        """네이티브 대화상자는 항상위 창 뒤로 숨어 '응답 없음'이 된다 → Qt 대화상자."""
        dlg = QFileDialog(self, "읽을 문서 선택")
        dlg.setFileMode(QFileDialog.ExistingFiles)
        dlg.setOption(QFileDialog.DontUseNativeDialog, True)
        dlg.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        dlg.setNameFilters(["모든 파일 (*.*)", "문서 (*.txt *.md *.docx *.pdf)"])
        dlg.setDirectory(self._start_dir())
        if dlg.exec():
            files = dlg.selectedFiles()
            if files:
                self._remember_dir(os.path.dirname(files[0]))
            self.enqueue(files)

    def enqueue(self, paths: list[str]) -> None:
        ok = []
        for p in paths:
            if os.path.splitext(p)[1].lower() in reader.SUPPORTED:
                ok.append(p)
            else:
                self.status.setText(f"지원하지 않는 형식: {os.path.basename(p)} "
                                    f"(txt·md·docx·pdf 만 됩니다)")
        if not ok:
            return
        self._queue.extend(ok)
        self.btn_add.setEnabled(False)
        self._pump()

    def _pump(self) -> None:
        if self._adder is not None and self._adder.isRunning():
            return
        if not self._queue:
            self.btn_add.setEnabled(True)
            self.reload_docs()
            self.status.setText("파일 추가 완료")
            return
        path = self._queue.pop(0)
        self.status.setText(f"변환 중… {os.path.basename(path)}  (남은 {len(self._queue)+1}개)")
        self._adder = Adder(path, self)
        self._adder.sig_done.connect(self._on_added)
        self._adder.sig_err.connect(self._on_add_err)
        self._adder.start()

    def _on_added(self, meta: dict) -> None:
        self.status.setText(f"추가됨: {meta['title']} · {meta['sentences']}문장 · "
                            f"태깅 {'완료' if meta['tagged'] else '없음'}")
        self.cur_slug = meta["slug"]
        self.reload_docs()
        self.load_selected(meta["slug"])
        self._adder = None
        self._pump()

    def _on_add_err(self, msg: str) -> None:
        self.status.setText(f"실패: {msg}")
        self._adder = None
        self._pump()

    # ---------------------------------------------------------------- 재생
    def cursor_sentence(self) -> int:
        """본문에서 커서가 놓인 문장 인덱스를 돌려준다."""
        sents = self.sentences or []
        if not sents:
            return 0
        pos = self.text.textCursor().position()
        off = 0
        for i, s in enumerate(sents):
            ln = len(s.get("text", "")) + 1        # 표시할 때 "\n" 로 이어 붙였다
            if pos < off + ln:
                return i
            off += ln
        return len(sents) - 1

    def toggle_play(self) -> None:
        if self.player and self.player.isRunning():
            if self.player._paused:
                # 일시정지 상태에서 커서를 옮겼으면 **그 자리에서 새로 시작**한다.
                # (그냥 resume 하면 커서를 무시하고 이어읽는 버그가 있었다)
                want = self.cursor_sentence()
                if want != int(self.player.i):
                    self.stop_play(silent=True)
                else:
                    self.player.pause(False)
                    self.btn_play.setText("⏸  일시정지")
                    self.status.setText("재생 중")
                    return
            else:
                self.player.pause(True)
                self.btn_play.setText("▶  계속")
                self.status.setText("일시정지")
                return

        if not self.cur_slug or not self.sentences:
            self.load_selected()
        if not self.cur_slug or not self.sentences:
            self.status.setText("먼저 문서를 추가/선택하세요")
            return
        if not reader.speak_ready():
            self.status.setText("엔진 TTS 준비 중… (음성 엔진이 켜져 있어야 합니다)")
            return

        # 시작점은 **항상 본문 커서 위치**다(확정). 처음부터 읽으려면 커서를 맨 위로.
        start = self.cursor_sentence()
        self.player = Player(self.cur_slug, self.sentences,
                             use_instruct=False, start_idx=start,   # 감정 지시 제거: instruct 없이 합성
                             speed=self.speed_value())
        self.player.sig_idx.connect(self.on_idx)
        self.player.sig_state.connect(self.on_state)
        self.player.sig_err.connect(lambda m: self.status.setText(m))
        self.player.start()
        self.btn_play.setText("⏸  일시정지")
        self.status.setText("재생 중")

    def stop_play(self, silent: bool = False) -> None:
        if self.player:
            self.player.stop()
            self.player.wait(3000)
            self.player = None
        self.btn_play.setText("▶  재생")
        if not silent:
            self.status.setText("정지")

    def jump(self, delta: int) -> None:
        if not self.sentences:
            return
        cur = self.player.i if (self.player and self.player.isRunning()) else 0
        nxt = max(0, min(len(self.sentences) - 1, cur + delta))
        was_running = bool(self.player and self.player.isRunning())
        if was_running:
            self.player.stop()
            self.player.wait(2000)
            self.player = None
        if self.cur_slug:
            reader.save_state(self.cur_slug, nxt)
        self.highlight(nxt)
        self.lbl_pos.setText(f"{nxt + 1} / {len(self.sentences)}")
        if was_running:
            meta = next((d for d in self.docs if d["slug"] == self.cur_slug), None)
            if meta:
                meta["idx"] = nxt
            self.toggle_play()

    def on_idx(self, idx: int) -> None:
        self.highlight(idx)
        self.lbl_pos.setText(f"{idx + 1} / {len(self.sentences)}")

    def on_state(self, state: str) -> None:
        if state == "done":
            self.btn_play.setText("▶  재생")
            self.status.setText("끝까지 읽었습니다")
            self.reload_docs()
        elif state == "stopped":
            self.btn_play.setText("▶  재생")
        else:
            self.status.setText(state)

    def highlight(self, idx: int) -> None:
        """현재 문장을 문단 배경색으로 칠하고 스크롤한다(포맷 직접 적용 — 확실히 보임)."""
        if idx < 0:
            return
        doc = self.text.document()
        block = doc.findBlockByNumber(idx)
        if not block.isValid():
            return

        prev = getattr(self, "_hl_block", None)
        if prev is not None and prev.isValid() and prev != block:
            cur = QTextCursor(prev)
            cur.select(QTextCursor.BlockUnderCursor)
            cur.setCharFormat(QTextCharFormat())      # 이전 하이라이트 제거

        cur = QTextCursor(block)
        cur.select(QTextCursor.BlockUnderCursor)
        fmt = QTextCharFormat()
        fmt.setBackground(QColor("#3a5580"))
        fmt.setForeground(QColor("#ffffff"))
        cur.mergeCharFormat(fmt)
        self._hl_block = block

        self.text.setTextCursor(QTextCursor(block))
        self.text.ensureCursorVisible()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.stop_play(silent=True)
        super().closeEvent(event)
