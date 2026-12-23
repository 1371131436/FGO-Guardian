"""Lazy native MuMu display and single-contact input."""

import ctypes as c
import os
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

DEFAULT_ROOT = os.environ.get("FGO_MUMU_DIR", "C:/Program Files/Netease/MuMuPlayer-12.0")


class MuMuIpcError(RuntimeError):
    pass


@dataclass(frozen=True)
class DragSelectResult:
    engaged: bool
    scroll_polls: int
    stationary_reached: bool
    stopped: bool
    duration_sec: float


def resolve_mumu_dll_path(mumu_root=DEFAULT_ROOT) -> Path:
    for folder in ("nx_main/sdk", "nx_device/12.0/shell/sdk"):
        path = Path(mumu_root) / folder / "external_renderer_ipc.dll"
        if path.is_file():
            return path
    raise MuMuIpcError(f"MuMu renderer DLL missing under {mumu_root}")


_INT = c.c_int
_SIGNATURES = {
    "nemu_connect": (_INT, [c.c_wchar_p, _INT]),
    "nemu_disconnect": (None, [_INT]),
    "nemu_capture_display": (
        _INT,
        [_INT, c.c_uint, _INT, c.POINTER(_INT), c.POINTER(_INT), c.c_void_p],
    ),
    "nemu_input_event_touch_down": (_INT, [_INT] * 4),
    "nemu_input_event_touch_up": (_INT, [_INT] * 2),
}


class MuMuIpcClient:
    def __init__(
        self,
        mumu_root=DEFAULT_ROOT,
        instance_index=1,
        *,
        display_id=0,
        dll=None,
        dll_path=None,
        clock=time.monotonic,
        sleeper=time.sleep,
    ):
        self.root, self.index, self.display_id = mumu_root, instance_index, display_id
        self.dll, self.dll_path = dll, dll_path
        self.clock, self.sleep = clock, sleeper
        self.handle = 0

    def connect(self):
        if self.handle:
            return self
        if self.dll is None:
            path = self.dll_path or resolve_mumu_dll_path(self.root)
            self.dll = c.CDLL(str(path))
        if isinstance(self.dll, c.CDLL):
            for name, (result, args) in _SIGNATURES.items():
                fn = getattr(self.dll, name)
                fn.restype, fn.argtypes = result, args
        handle = self.dll.nemu_connect(str(self.root), self.index)
        if handle <= 0:
            raise MuMuIpcError(f"nemu_connect failed: {handle}")
        self.handle = handle
        return self

    def close(self):
        if self.handle:
            handle, self.handle = self.handle, 0
            self.dll.nemu_disconnect(handle)

    def __enter__(self):
        return self.connect()

    def __exit__(self, *exc):
        self.close()

    def _call(self, name, *args):
        if not self.handle:
            raise MuMuIpcError("not connected")
        rc = getattr(self.dll, name)(self.handle, self.display_id, *args)
        if rc != 0:
            raise MuMuIpcError(f"{name} failed: {rc}")

    def capture_bgr(self):
        w, h = _INT(), _INT()
        size_args = c.pointer(w), c.pointer(h)
        self._call("nemu_capture_display", 0, *size_args, None)
        width, height = w.value, h.value
        size = width * height * 4
        if min(width, height) <= 0 or size > 2**31 - 1:
            raise MuMuIpcError("invalid display size")
        pixels = (c.c_ubyte * size)()
        self._call("nemu_capture_display", size, *size_args, pixels)
        if (w.value, h.value) != (width, height):
            raise MuMuIpcError("display resized during capture")
        rgba = np.ctypeslib.as_array(pixels).reshape(height, width, 4)
        return np.flipud(rgba)[:, :, [2, 1, 0]].copy()

    def touch_down(self, x, y):
        self._call("nemu_input_event_touch_down", x, y)

    def touch_up(self):
        self._call("nemu_input_event_touch_up")

    def tap(self, x, y, *, hold_sec=0.06, delay_sec=0.5):
        try:
            self.touch_down(x, y)
            self.sleep(hold_sec)
        finally:
            self.touch_up()
        self.sleep(delay_sec)

    def _slide(self, x, y, end_x, end_y, steps, seconds, stop):
        if steps < 1:
            raise ValueError("positive step count required")
        for i in range(1, steps + 1):
            self.sleep(seconds / steps)
            if stop():
                return False
            self.touch_down(
                round(x + (end_x - x) * i / steps), round(y + (end_y - y) * i / steps)
            )
        return True

    def swipe(
        self,
        x1,
        y1,
        x2,
        y2,
        *,
        duration_sec=0.4,
        steps=16,
        hold_start_sec=0.0,
        hold_end_sec=0.0,
        delay_sec=0.5,
        stop_fn=None,
    ):
        stop = stop_fn or (lambda: False)
        if stop():
            return
        try:
            self.touch_down(x1, y1)
            self.sleep(hold_start_sec)
            if not self._slide(x1, y1, x2, y2, steps, duration_sec, stop):
                return
            self.sleep(hold_end_sec)
        finally:
            self.touch_up()
        self.sleep(delay_sec)

    def drag_select_to_bottom(
        self,
        start_x,
        start_y,
        engage_x,
        bottom_x,
        bottom_y,
        *,
        hold_start_sec=0.80,
        hold_end_sec: float = 0.08,
        release_delay_sec: float = 0.55,
        horizontal_steps=8,
        vertical_steps=18,
        max_scroll_sec=18.0,
        stable_sec=1.2,
        poll_interval_sec=0.25,
        sweep_bottom_x_range=(136, 940),
        sweep_bottom_y=645,
        sweep_steps=6,
        frame_fn=None,
        is_stationary_fn=None,
        stop_fn=None,
    ) -> DragSelectResult:
        if is_stationary_fn is None:
            from .fast_sell import is_grid_stationary

            is_stationary_fn = is_grid_stationary
        if poll_interval_sec <= 0:
            raise ValueError("positive poll interval required")
        stop = stop_fn or (lambda: False)
        capture = frame_fn or self.capture_bgr
        started = self.clock()
        if stop():
            return DragSelectResult(False, 0, False, True, 0.0)
        polls = 0
        stationary = False
        try:
            self.touch_down(start_x, start_y)
            self.sleep(hold_start_sec)
            engaged = self._slide(
                start_x, start_y, engage_x, start_y, horizontal_steps, 0.18, stop
            )
            stopped = not engaged or not self._slide(
                engage_x, start_y, bottom_x, bottom_y, vertical_steps, 0.35, stop
            )
            unchanged_since = self.clock()
            deadline = unchanged_since + max_scroll_sec
            previous = None
            while not stopped and self.clock() < deadline:
                if stop():
                    stopped = True
                    break
                self.touch_down(bottom_x, bottom_y)
                current = capture()
                polls += 1
                if previous is None or not is_stationary_fn(previous, current):
                    unchanged_since = self.clock()
                elif self.clock() - unchanged_since >= stable_sec:
                    stationary = True
                    break
                previous = current
                self.sleep(min(poll_interval_sec, max(0, deadline - self.clock())))
            stopped = stopped or stop()
            if not stopped and sweep_bottom_x_range:
                left, right = sweep_bottom_x_range
                y = sweep_bottom_y
                stopped = not (
                    self._slide(bottom_x, bottom_y, right, y, 4, 0.08, stop)
                    and self._slide(right, y, left, y, sweep_steps, 0.15, stop)
                    and self._slide(left, y, right, y, sweep_steps, 0.15, stop)
                )
            if not stopped:
                self.sleep(hold_end_sec)
        finally:
            self.touch_up()
        if not stopped:
            self.sleep(release_delay_sec)
        return DragSelectResult(
            engaged, polls, stationary, stopped, self.clock() - started
        )
