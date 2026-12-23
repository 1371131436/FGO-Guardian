import json, subprocess, shutil, time, sys, os, ctypes, logging, threading, hashlib
from pathlib import Path
from datetime import datetime
from PIL import Image
import cv2, numpy as np
import bbc

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
R = ROOT / "runtime"
R.mkdir(exist_ok=True)
MUMU_ROOT = Path(os.environ.get("FGO_MUMU_DIR", "C:/Program Files/Netease/MuMuPlayer-12.0"))
ADB = Path(os.environ.get("FGO_ADB_PATH", str(MUMU_ROOT / "nx_main/adb.exe")))
MANAGER = ADB.with_name("MuMuManager.exe")
BBC = Path(os.environ.get("FGO_BBC_DIR", "C:/BBchannel"))
SERIAL = os.environ.get("FGO_ADB_SERIAL", "127.0.0.1:16416")
PKG = os.environ.get("FGO_ANDROID_PKG", "com.bilibili.fatego")
STOP = R / "stop"
CREATE = subprocess.CREATE_NO_WINDOW
ctypes.windll.user32.SetProcessDPIAware()


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
    tmp.replace(path)


def adb(*args):
    return subprocess.check_output(
        [str(ADB), "-s", SERIAL, *args],
        timeout=12,
        creationflags=CREATE,
        stderr=subprocess.STDOUT,
    )


def _frame():
    if not any(
        b"mCurrentFocus" in line and PKG.encode() + b"/" in line
        for line in adb("shell", "dumpsys", "window").splitlines()
    ):
        raise RuntimeError("FGO not in foreground")
    x = cv2.imdecode(np.frombuffer(adb("exec-out", "screencap", "-p"), np.uint8), 1)
    if x is None or x.shape != (720, 1280, 3) or x.std() < 4:
        raise RuntimeError("invalid frame")
    return x


def screen():
    # Only retry the read, never the previous input.
    for attempt in range(3):
        try:
            return _frame()
        except RuntimeError as exc:
            if str(exc) != "invalid frame" or attempt == 2:
                raise
            time.sleep(0.9)


def write(path, x):
    path.write_bytes(cv2.imencode(".png", x)[1].tobytes())


def thumb(frame):
    return cv2.resize(
        cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (64, 36), interpolation=cv2.INTER_AREA
    )


def diff(a, b):
    return float(cv2.absdiff(a, b).mean())


def idle(im):
    if im.size != (806, 629):
        return None
    a = np.asarray(im)[526:589, 357:418]
    b = np.asarray(Image.open(ROOT / "start-button.png").convert("RGB"))
    if diff(a, b) < 6:
        return True
    stop = np.asarray(Image.open(ROOT / "stop-button.png").convert("RGB"))
    if diff(a, stop) < 6:
        return False
    return None


class Watch:
    def __init__(self):
        self.start = time.monotonic()
        self.prev = None
        self.running = False
        self.stops = 0
        self.errors = 0

    def check(self, now, frame, is_idle):
        if frame is None or is_idle is None:
            self.errors += 1
            return "offline" if self.errors >= 2 else None
        self.errors = 0
        if is_idle:
            self.stops += 1
            if self.running and self.stops >= 2:
                return "stopped"
            if not self.running:
                self.start = now
        else:
            self.stops = 0
            self.running = True
        small = thumb(frame)
        if self.prev is None or diff(small, self.prev) > 16:
            self.prev = small
            self.start = now
        if self.running and now - self.start >= 300:
            return "stalled"


def inspect_bbc():
    h = bbc.window()
    if bbc.w.IsIconic(h):
        bbc.w.ShowWindow(h, 4)
        time.sleep(0.7)
    return bbc.capture(h)


if __name__ == "__main__":
    im = inspect_bbc()
    print("BBC idle", idle(im))
    x = screen()
    write(R / "game.png", x)
    print(x.shape)
