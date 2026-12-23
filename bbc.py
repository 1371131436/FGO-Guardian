from pathlib import Path
import ctypes, time, win32gui as w, win32ui, win32process
from PIL import Image


def window():
    hs = []
    w.EnumWindows(
        lambda h, _: (
            hs.append(h)
            if w.GetWindowText(h).startswith("BBchannel64位  version")
            and w.GetClassName(h) == "TkTopLevel"
            else None
        ),
        None,
    )
    if len(hs) != 1:
        raise RuntimeError("BBC window count " + str(len(hs)))
    return hs[0]


def capture(h):
    mini = w.IsIconic(h)
    if mini:
        raise RuntimeError("BBC minimized: restore once before starting")
    x, y, r, b = w.GetWindowRect(h)
    W, H = r - x, b - y
    dc = w.GetWindowDC(h)
    src = win32ui.CreateDCFromHandle(dc)
    dst = src.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    bmp.CreateCompatibleBitmap(src, W, H)
    prev = dst.SelectObject(bmp)
    try:
        if not ctypes.windll.user32.PrintWindow(h, dst.GetSafeHdc(), 2):
            raise RuntimeError("PrintWindow")
        return Image.frombuffer(
            "RGB", (W, H), bmp.GetBitmapBits(True), "raw", "BGRX", 0, 1
        ).copy()
    finally:
        dst.SelectObject(prev)
        dst.DeleteDC()
        src.DeleteDC()
        w.ReleaseDC(h, dc)
        w.DeleteObject(bmp.GetHandle())


if __name__ == "__main__":
    ctypes.windll.user32.SetProcessDPIAware()
    im = capture(window())
    print(im.size)
    im.thumbnail((950, 730))
    im.save("runtime/bbc.png")


def notices():
    h = window()
    pid = win32process.GetWindowThreadProcessId(h)[1]
    ans = []

    def add(x, _):
        if (
            w.IsWindowVisible(x)
            and w.GetWindowText(x) == "脚本停止！"
            and win32process.GetWindowThreadProcessId(x)[1] == pid
        ):
            rows = []

            def read(c, _):
                if w.GetClassName(c) == "Static":
                    buf = ctypes.create_unicode_buffer(1024)
                    ctypes.windll.user32.SendMessageTimeoutW(
                        c, 13, 1024, buf, 2, 500, None
                    )
                    rows.append(buf.value)

            w.EnumChildWindows(x, read, None)
            ans.append((x, " ".join(rows)))

    w.EnumWindows(add, None)
    return ans
