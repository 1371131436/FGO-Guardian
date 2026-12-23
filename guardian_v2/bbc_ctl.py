"""Lab-only BBC control. Importing this module never opens a window or starts BBC."""

from __future__ import annotations

import ctypes
import json
import re
import shutil
import tempfile
import time
from pathlib import Path

from .config import ROOT, enforce_bbc_redlines, load_config, original_bbc_dir, read_json

WM_COMMAND, IDOK = 273, 1
OPEN_TITLE = "选择要打开的配置文件"
STOP_TITLE = "脚本停止！"
COMMAND = re.compile(
    r"v2:(version|status|start|confirm|cancel|set_count:(0|[1-9][0-9]{0,3})|set_dreamfire:[1-6]:[0-9]|set_ignore_bond:[1-6]:[01])"
)


def sync_settings_to_lab(src_dir, lab_dir):
    """Copy settings and sibling assets, never UIsettings or executable files."""
    src, lab = Path(src_dir).resolve(), Path(lab_dir).resolve()
    if (
        lab.name != "bbc-lab"
        or lab.parent.name != "runtime"
        or lab.is_relative_to(src.parent)
        or lab.is_relative_to(original_bbc_dir().resolve())
    ):
        raise ValueError("invalid lab destination")
    if not src.is_dir():
        raise FileNotFoundError(src)
    for folder, dest, pattern in (
        (src, "settings", "*.json"),
        (src.parent / "assets", "assets", "*"),
    ):
        for source in folder.rglob(pattern):
            if not source.is_file():
                continue
            target = lab / dest / source.relative_to(folder)
            if not source.resolve().is_relative_to(
                src.parent
            ) or not target.resolve().is_relative_to(lab / dest):
                raise ValueError("linked path outside settings or assets")
            if not target.exists() or (source.stat().st_size, source.stat().st_mtime_ns) != (
                target.stat().st_size,
                target.stat().st_mtime_ns,
            ):
                target.parent.mkdir(parents=True, exist_ok=True)
                # Replace instead of overwriting a possibly hard-linked file.
                with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
                    copy = Path(tmp) / "copy"
                    shutil.copy2(source, copy)
                    copy.replace(target)


class _Windows:
    def __init__(self):
        import bbc
        import win32api

        self.bbc, self.api, self.w = bbc, win32api, bbc.w

    def pid(self, hwnd):
        return self.bbc.win32process.GetWindowThreadProcessId(hwnd)[1]

    def identity(self):
        hwnd = self.bbc.window()
        pid = self.pid(hwnd)
        process = self.api.OpenProcess(0x410, False, pid)
        try:
            exe = self.bbc.win32process.GetModuleFileNameEx(process, 0)
        finally:
            process.Close()
        return hwnd, pid, Path(exe)

    def dialogs(self, pid, title=None):
        result = []

        def add(h, _):
            if (
                self.w.IsWindowVisible(h)
                and self.pid(h) == pid
                and self.w.GetClassName(h) == "#32770"
                and (title is None or self.w.GetWindowText(h) == title)
            ):
                result.append(h)

        self.w.EnumWindows(add, None)
        return result

    def set_path(self, dialog, path):
        edits = []

        def add(h, _):
            if self.w.GetClassName(h) == "Edit" and self.w.GetDlgCtrlID(h) == 1148:
                edits.append(h)

        self.w.EnumChildWindows(dialog, add, None)
        if len(edits) != 1:
            raise RuntimeError("ambiguous file edit")
        self.w.SendMessage(edits[0], 12, 0, str(path))
        buf = ctypes.create_unicode_buffer(len(str(path)) * 2 + 2)
        ctypes.windll.user32.SendMessageW(edits[0], 13, len(buf), buf)
        if buf.value != str(path):
            raise RuntimeError("path mismatch")

    def post(self, h, command):
        self.w.PostMessage(h, WM_COMMAND, command, 0)


class BBCController:
    sync_settings_to_lab = staticmethod(sync_settings_to_lab)

    def __init__(self, config=None, *, windows=None, validate_lab=None, runtime=None, timeout=6.0):
        self.config = config or load_config()
        self.runtime = Path(runtime) if runtime else ROOT / "runtime"
        self.lab = self.runtime / "bbc-lab"
        self.stop = self.runtime / "stop"
        self.windows = windows
        self.validate_lab = validate_lab
        self.timeout = timeout
        self._identity = None

    def verify_lab(self):
        if self.validate_lab is None:
            import setup_lab

            if self.lab != setup_lab.LAB:
                raise ValueError("unexpected lab")
            self.validate_lab = setup_lab.validate
        self.validate_lab(self.lab)
        if self.windows is None:
            self.windows = _Windows()
        hwnd, pid, exe = self.windows.identity()
        expected = self.lab / "dist/BBchannel64/BBchannel.exe"
        if Path(exe).resolve() != expected.resolve() or expected.resolve() != expected.absolute():
            raise RuntimeError("not lab BBC")
        if self._identity and self._identity != (hwnd, pid):
            raise RuntimeError("BBC changed")
        self._identity = hwnd, pid
        return hwnd, pid

    def _guard(self):
        if self.stop.exists():
            raise RuntimeError("stopped")

    def _wait(self, probe):
        deadline = time.monotonic() + self.timeout
        while True:
            self._guard()
            result = probe()
            if result:
                return result
            if time.monotonic() >= deadline:
                raise TimeoutError("BBC dialog")
            time.sleep(0.1)

    def ask_tk(self, op: str, timeout: float = 6.0) -> str:
        if not COMMAND.fullmatch(op):
            raise ValueError("unsupported command")
        gated = op not in ("v2:version", "v2:status", "v2:cancel")
        if gated:
            self._guard()
        _, pid = self.verify_lab()
        channel = self.runtime / "p3"
        channel.mkdir(parents=True, exist_ok=True)
        req, reply = (channel / f"{pid}.{suffix}" for suffix in ("request", "reply"))
        lock = channel / f"{pid}.v2-lock"
        lock.touch(exist_ok=False)
        tmp = req.with_suffix(".v2-tmp")
        try:
            if req.exists():
                raise RuntimeError("BBC busy")
            reply.unlink(missing_ok=True)
            tmp.write_text(op, encoding="ascii")
            if gated:
                self._guard()
            tmp.rename(req)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if reply.exists():
                    rc, value = reply.read_text(encoding="utf-8").split("\n", 1)
                    if rc != "0":
                        raise RuntimeError(value.strip())
                    return value.strip()
                time.sleep(0.05)
            req.unlink(missing_ok=True)
            raise TimeoutError(op)
        finally:
            tmp.unlink(missing_ok=True)
            lock.unlink(missing_ok=True)

    def status(self) -> dict:
        state = json.loads(self.ask_tk("v2:status"))
        state["notices"] = self.windows.bbc.notices()
        return state

    def read_and_dismiss_notice(self) -> str | None:
        _, pid = self.verify_lab()
        notices = self.windows.bbc.notices()
        if not notices:
            return None
        h, text = notices[0]
        if h not in self.windows.dialogs(pid, STOP_TITLE):
            raise RuntimeError("wrong notice")
        try:
            image = self.windows.bbc.capture(h)
            folder = self.config.runtime / "notices"
            folder.mkdir(parents=True, exist_ok=True)
            image.save(folder / f"{time.time_ns()}.png")
        except (OSError, RuntimeError):
            pass
        if h not in self.windows.dialogs(pid, STOP_TITLE):
            raise RuntimeError("notice changed")
        self.windows.post(h, IDOK)
        return text

    def load_profile(self, profile_path: Path):
        self._guard()
        path = Path(profile_path).resolve(strict=True)
        roots = (self.config.runtime / "profiles", ROOT / self.config.bbc_settings_dir)
        if (
            not path.is_file()
            or path.suffix.lower() != ".json"
            or not any(path.is_relative_to(root.resolve()) for root in roots)
        ):
            raise ValueError("unapproved profile path")
        script = read_json(path)
        if (
            not isinstance(script, dict)
            or not {"assistIdx", "usedServant", "NPlevel"} <= script.keys()
        ):
            raise ValueError("unknown BBC profile")
        mode = "continuous" if script.get("clearAP") == 1 else "trial"
        expected = enforce_bbc_redlines(script, self.config, battle_mode=mode)
        # Stock BBC profiles may restrict apple choice more than the policy.
        if script.get("allowOtherApple") == 0:
            expected["allowOtherApple"] = 0
        if script != expected:
            raise ValueError("sanitize BBC profile before loading")
        hwnd, pid = self.verify_lab()
        if self.windows.dialogs(pid):
            raise RuntimeError("BBC busy")
        self._guard()
        self.windows.post(hwnd, 8)
        dialogs = self._wait(lambda: self.windows.dialogs(pid, OPEN_TITLE))
        if len(dialogs) != 1:
            raise RuntimeError("ambiguous open dialog")
        dialog = dialogs[0]
        self.windows.set_path(dialog, path)
        self.verify_lab()
        if self.windows.dialogs(pid) != [dialog] or read_json(path) != script:
            raise RuntimeError("dialog or profile changed")
        self._guard()
        self.windows.post(dialog, IDOK)
        self._wait(lambda: dialog not in self.windows.dialogs(pid))
        if self.windows.dialogs(pid):
            raise RuntimeError("additional dialog")

    def set_battle_count(self, count: int):
        if type(count) is not int or not 0 <= count <= 9999:
            raise ValueError("invalid battle count")
        value = self.ask_tk(f"v2:set_count:{count}")
        if value != str(count):
            raise RuntimeError("count mismatch")
        return value

    def set_dreamfire(self, slot: int, count: int):
        if type(slot) is not int or not 1 <= slot <= 6:
            raise ValueError("invalid slot")
        if type(count) is not int or not 0 <= count <= 9:
            raise ValueError("invalid dreamfire count")
        value = self.ask_tk(f"v2:set_dreamfire:{slot}:{count}")
        if value != str(count):
            raise RuntimeError("dreamfire mismatch")
        return value

    def set_ignore_bond(self, slot: int, enabled: bool):
        if type(slot) is not int or not 1 <= slot <= 6:
            raise ValueError("invalid slot")
        flag = "1" if enabled else "0"
        value = self.ask_tk(f"v2:set_ignore_bond:{slot}:{flag}")
        if value != flag:
            raise RuntimeError("ignore_bond mismatch")
        return bool(int(value))

    def start_and_confirm(self, verify_dialog_fn=None):
        """An optional predicate receives the status dict and must return True."""
        self._guard()
        if self.ask_tk("v2:start") != "started":
            raise RuntimeError("start failed")

        def preview():
            state = self.status()
            if state["notices"]:
                raise RuntimeError("BBC stopped")
            return state if state.get("has_confirm_dialog") is True else None

        try:
            state = self._wait(preview)
            if verify_dialog_fn is not None and verify_dialog_fn(state) is not True:
                raise RuntimeError("dialog rejected")
            self._guard()
        except Exception:
            try:
                self.ask_tk("v2:cancel")
            except (RuntimeError, OSError):
                pass
            raise
        return self.ask_tk("v2:confirm")
