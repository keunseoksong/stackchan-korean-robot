# -*- coding: utf-8 -*-
"""StackChan 트레이 앱 — 서버 관리 + 낭독 창 + 음성/음악 볼륨.

시스템 Python(tkinter 내장)으로 실행한다. 서버는 runtime 임베디드 Python이 별도 프로세스로 돌고,
이 앱은 그 프로세스를 켜고 끄면서 낭독 창·볼륨을 제어한다.

실행: py -3 D:\\Stackchan\\launcher.py
"""
import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.request

if getattr(sys, "frozen", False):
    BASE = os.path.dirname(os.path.abspath(sys.executable))   # exe 모드
else:
    BASE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(BASE, "src", "main", "xiaozhi-server")
RUNTIME = os.path.join(BASE, "runtime", "python.exe")
VOLUMES = os.path.join(BASE, "volumes.json")
CONTROL_URL = "http://127.0.0.1:8781/reader/control"

if BASE not in sys.path:
    sys.path.insert(0, BASE)

_icon = None
_cmd_q = queue.Queue()
_LOGFILE = None


def log(msg: str) -> None:
    """콘솔 없이 돌기 때문에 logs\\launcher.log 에도 남긴다."""
    global _LOGFILE
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        if _LOGFILE is None:
            d = os.path.join(BASE, "logs")
            os.makedirs(d, exist_ok=True)
            _LOGFILE = open(os.path.join(d, "launcher.log"), "a", encoding="utf-8")
        _LOGFILE.write(line + "\n")
        _LOGFILE.flush()
    except Exception:
        pass
_server_proc = None


# ---------------------------------------------------------------- volumes

def load_volumes() -> dict:
    try:
        with open(VOLUMES, "r", encoding="utf-8") as f:
            v = json.load(f)
    except Exception:
        v = {}
    return {"voice": int(v.get("voice", 80)), "music": int(v.get("music", 65))}


def save_volumes(v: dict) -> None:
    try:
        with open(VOLUMES, "w", encoding="utf-8") as f:
            json.dump(v, f, ensure_ascii=False, indent=1)
    except Exception as e:
        print("[launcher] volume save failed: %s" % e, flush=True)


# ---------------------------------------------------------------- head pose

HEAD_FILE = os.path.join(BASE, "head.json")
HEAD_DEFAULT = {"yaw": -20, "pitch": 20}


def load_head() -> dict:
    try:
        with open(HEAD_FILE, "r", encoding="utf-8") as f:
            v = json.load(f)
    except Exception:
        v = {}
    return {"yaw": int(v.get("yaw", HEAD_DEFAULT["yaw"])),
            "pitch": int(v.get("pitch", HEAD_DEFAULT["pitch"]))}


def save_head(v: dict) -> None:
    try:
        with open(HEAD_FILE, "w", encoding="utf-8") as f:
            json.dump(v, f, ensure_ascii=False, indent=1)
        log("[launcher] head pose yaw=%s pitch=%s" % (v.get("yaw"), v.get("pitch")))
    except Exception as e:
        print("[launcher] head save failed: %s" % e, flush=True)


def _set_head(yaw=None, pitch=None) -> None:
    v = load_head()
    if yaw is not None:
        v["yaw"] = int(yaw)
    if pitch is not None:
        v["pitch"] = int(pitch)
    save_head(v)


def _head_checked(axis: str, value: int):
    def _checked(item):
        return load_head()[axis] == value
    return _checked


def _set_head_action(axis: str, value: int):
    """pystray 는 액션의 인자 개수를 1개 또는 2개로 제한한다 — 3개짜리 람다는 ValueError."""
    def _apply(icon, item):
        _set_head(**{axis: value})
    return _apply


def _head_label(item):
    v = load_head()
    return "🎯 음악 헤드 위치 (위 %d° · 좌우 %d°)" % (v["pitch"], v["yaw"])


# ---------------------------------------------------------------- server

def server_running() -> bool:
    global _server_proc
    return _server_proc is not None and _server_proc.poll() is None


def start_server() -> None:
    global _server_proc
    if server_running():
        return
    src = os.path.join(BASE, "src", "main", "xiaozhi-server")
    runtime = os.path.join(BASE, "runtime", "python.exe")
    logs = os.path.join(BASE, "logs")
    os.makedirs(logs, exist_ok=True)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONPATH"] = src
    env["STACKCHAN_HOME"] = BASE
    extra = os.path.join(BASE) + os.pathsep
    ffmpeg_bin = r"C:\Program Files\ffmpeg-6.0-full_build\bin"
    if os.path.isdir(ffmpeg_bin):
        extra += ffmpeg_bin + os.pathsep
    env["PATH"] = extra + env.get("PATH", "")
    logf = open(os.path.join(logs, "server.log"), "ab")
    _server_proc = subprocess.Popen(
        [runtime, "-u", "app.py"],
        cwd=src,
        stdout=logf,
        stderr=subprocess.STDOUT,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    log("[launcher] server started pid=%s" % _server_proc.pid)


def stop_server() -> None:
    global _server_proc
    if _server_proc is None:
        return
    try:
        subprocess.run(
            ["taskkill", "/PID", str(_server_proc.pid), "/T", "/F"],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except Exception as e:
        print("[launcher] stop failed: %s" % e, flush=True)
    _server_proc = None


# ---------------------------------------------------------------- reader api

def reader_post(payload: dict, timeout=8) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(CONTROL_URL, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace") or "{}")
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---------------------------------------------------------------- tray

def _make_image():
    """트레이 아이콘 — 단축아이콘(exe)과 같은 그림을 쓴다: BASE\\tray_icon.ico.

    PyInstaller --icon 도 같은 파일을 쓰므로 탐색기 단축아이콘과 트레이가 일치한다.
    ico 를 못 읽으면 예전처럼 코드로 그린 아이콘으로 대체한다.
    """
    from PIL import Image

    path = os.path.join(BASE, "tray_icon.ico")
    try:
        im = Image.open(path)
        try:
            sizes = list((im.info or {}).get("sizes") or [])
            if sizes:
                im.size = max(sizes, key=lambda t: t[0] * t[1])   # 가장 큰 프레임
                im.load()
        except Exception:
            pass
        return im.convert("RGBA")
    except Exception as e:
        log("tray_icon.ico 로드 실패 → 그린 아이콘으로 대체: %s" % e)

    from PIL import ImageDraw

    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # 바탕 원
    d.ellipse([3, 3, 61, 61], fill=(24, 27, 33, 255))
    # 링
    d.ellipse([3, 3, 61, 61], outline=(74, 163, 255, 255), width=3)
    # M (굵은 선)
    pts = [(18, 45), (18, 22), (32, 38), (46, 22), (46, 45)]
    d.line(pts, fill=(240, 245, 250, 255), width=5, joint="curve")
    return img


def _open_reader():
    _cmd_q.put(("reader", None))


def _open_volume(kind):
    _cmd_q.put(("volume", kind))


def _toggle_server(icon, item):
    if server_running():
        stop_server()
    else:
        start_server()
    icon.update_menu()


def _server_label(item):
    return "● 서버 실행 중  (클릭하면 중지)" if server_running() else "○ 서버 중지됨  (클릭하면 시작)"


def _quit(icon, item):
    stop_server()
    icon.stop()
    _cmd_q.put(("quit", None))


def _open_logs():
    try:
        os.startfile(os.path.join(BASE, "logs"))
    except Exception:
        pass


def _open_folder():
    try:
        os.startfile(BASE)
    except Exception:
        pass


def build_menu():
    import pystray

    return pystray.Menu(
        pystray.MenuItem(_server_label, _toggle_server),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("📖 낭독 창 열기", lambda i, it: _open_reader(), default=True),
        pystray.MenuItem("🔊 볼륨 (음성·음악)", lambda i, it: _open_volume("voice")),
        pystray.MenuItem(_head_label, pystray.Menu(
            pystray.MenuItem("위로 드는 각도", pystray.Menu(*[
                pystray.MenuItem("%d°" % p, _set_head_action("pitch", p),
                                 checked=_head_checked("pitch", p), radio=True)
                for p in (10, 15, 18, 20, 25, 30)
            ])),
            pystray.MenuItem("좌우 각도(오른쪽 +)", pystray.Menu(*[
                pystray.MenuItem("%+d°" % y, _set_head_action("yaw", y),
                                 checked=_head_checked("yaw", y), radio=True)
                for y in (-30, -25, -20, -15, -10, 0, 10, 20, 30)
            ])),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("기본값(위 20° · 좌우 -20°)",
                             lambda i, it: _set_head(yaw=HEAD_DEFAULT["yaw"],
                                                     pitch=HEAD_DEFAULT["pitch"])),
        )),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("📂 폴더 열기", lambda i, it: _open_folder()),
        pystray.MenuItem("📝 로그 폴더", lambda i, it: _open_logs()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("종료", _quit),
    )


def tray_main():
    global _icon
    import pystray

    _icon = pystray.Icon("StackChan", _make_image(), "StackChan", build_menu())
    _icon.run_detached()


# ---------------------------------------------------------------- gui

def run_gui():
    import tkinter as tk
    from tkinter import messagebox

    import reader_window

    try:
        from tkinterdnd2 import TkinterDnD

        root = TkinterDnD.Tk()   # 드래그&드롭 지원 루트
    except Exception:
        root = tk.Tk()
    root.withdraw()
    reader_win = {"w": None}
    vol_win = {"w": None}

    def open_reader():
        if reader_win["w"] is not None and reader_win["w"].alive():
            reader_win["w"].show()
            return
        reader_win["w"] = reader_window.ReaderWindow(root)

    def open_volume(kind):
        if vol_win["w"] is not None and vol_win["w"].alive():
            vol_win["w"].focus(kind)
            return
        vol_win["w"] = VolumeWindow(root, kind)

    def pump():
        try:
            while True:
                cmd, arg = _cmd_q.get_nowait()
                if cmd == "reader":
                    open_reader()
                elif cmd == "volume":
                    open_volume(arg)
                elif cmd == "quit":
                    root.quit()
                    return
        except queue.Empty:
            pass
        root.after(120, pump)

    root.after(120, pump)
    root.mainloop()


class VolumeWindow:
    """음성/음악 볼륨 조절 창."""

    def __init__(self, master, kind="voice"):
        import tkinter as tk

        self.master = master
        self.top = tk.Toplevel(master)
        self.top.title("StackChan 볼륨")
        self.top.geometry("360x230")
        self.top.attributes("-topmost", True)
        vols = load_volumes()

        self.labels = {}
        self.scales = {}
        for key, title in (("voice", "🔊 음성"), ("music", "🎵 음악")):
            tk.Label(self.top, text=title, anchor="w", font=("Malgun Gothic", 10, "bold")).pack(
                fill="x", padx=14, pady=(12, 0)
            )
            var = tk.IntVar(value=vols[key])
            s = tk.Scale(
                self.top, from_=0, to=100, orient="horizontal", variable=var,
                command=lambda _v, k=key: self.on_change(k),
            )
            s.pack(fill="x", padx=14)
            self.scales[key] = s
            lbl = tk.Label(self.top, text=self.desc(key, vols[key]), anchor="w", fg="#555")
            lbl.pack(fill="x", padx=14)
            self.labels[key] = lbl

        tk.Button(self.top, text="닫기", command=self.close).pack(pady=8)
        self.top.protocol("WM_DELETE_WINDOW", self.close)

    @staticmethod
    def desc(key, value):
        db = (value - 100) * 0.15
        if key == "voice":
            return "음성 크기: %d (%+.1f dB, 100=원음)" % (value, db)
        return "음악 크기: %d (%+.1f dB, 100=원음)" % (value, db)

    def on_change(self, key):
        v = {"voice": self.scales["voice"].get(), "music": self.scales["music"].get()}
        save_volumes(v)
        self.labels[key].config(text=self.desc(key, v[key]))

    def focus(self, kind):
        self.top.lift()
        self.top.attributes("-topmost", True)

    def alive(self):
        try:
            return bool(self.top.winfo_exists())
        except Exception:
            return False

    def close(self):
        self.top.destroy()


_SINGLETON_HANDLE = None


def _single_instance() -> bool:
    """중복 실행 방지 — 이미 실행 중이면 False.

    음성서버(VoiceServer)와 같은 방식: 이름 있는 뮤텍스를 잡고,
    이미 잡혀 있으면(ERROR_ALREADY_EXISTS=183) 중복으로 본다.
    핸들은 프로세스가 끝날 때까지 붙들고 있어야 하므로 전역에 보관한다
    (프로세스가 죽으면 Windows가 자동으로 해제한다).
    """
    global _SINGLETON_HANDLE
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return True
    k32 = ctypes.windll.kernel32
    h = None
    for name in (r"Global\StackChan_Tray", r"Local\StackChan_Tray"):
        try:
            h = k32.CreateMutexW(None, wintypes.BOOL(False), name)
        except Exception:
            h = None
        if h:
            break
    if not h:          # 권한 등으로 판단 불가 — 막지 않고 통과시킨다
        return True
    if k32.GetLastError() == 183:      # ERROR_ALREADY_EXISTS
        k32.CloseHandle(h)
        return False
    _SINGLETON_HANDLE = h
    return True


def main() -> int:
    # 단축아이콘을 다시 눌러도 트레이·서버가 중복 기동되지 않게 조용히 끝낸다.
    if not _single_instance():
        return 0

    import tkinter  # noqa: F401  (GUI 가능 여부 조기 확인)

    # 재부팅 후 시작프로그램으로 뜰 때 서버까지 자동 기동한다.
    try:
        start_server()
    except Exception as e:
        log("[launcher] auto start failed: %s" % e)
    tray_main()
    run_gui()
    return 0


if __name__ == "__main__":
    sys.exit(main())
