"""Zero-token local raid sentinel for FGO-Guardian v2.

By default polls isolated bbc-lab and MuMu 12-1 without game inputs.
Only --auto-sell-resume enables full-box recovery. Emits a structured alert
whenever a stop notice, unexpected dialog, stall, low count, disconnect, or
STOP file is detected so an outer orchestrator can take over within seconds.
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import json
import re
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bbc
import win32gui as w

from guardian_v2 import BBCController, load_config
from guardian_v2 import (
    FastExpSellDriver,
    FullBoxClearer,
    MuMuIpcClient,
    RuntimeJournal,
    classify_notice,
    detect_full_servant_box_popup,
)
from guardian_v2.config import atomic_json, is_stop_requested, read_json

ALERT_PATH = ROOT / "runtime/v2/sentinel_alert.json"
STATE_PATH = ROOT / "runtime/v2/patrol_state.json"


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _read_dialog_text(hwnd: int) -> str:
    parts: list[str] = []

    def cb(child, _):
        if w.GetClassName(child) == "Static":
            buf = ctypes.create_unicode_buffer(1024)
            ctypes.windll.user32.SendMessageTimeoutW(child, 13, 1024, buf, 2, 500, None)
            val = buf.value.strip()
            if val:
                parts.append(val)

    try:
        w.EnumChildWindows(hwnd, cb, None)
    except Exception:
        pass
    return "\n".join(parts)


def _capture_evidence(tag: str) -> dict[str, str | None]:
    import device

    out: dict[str, str | None] = {"game": None, "bbc": None}
    v2_dir = ROOT / "runtime/v2"
    v2_dir.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            [str(device.ADB), "connect", device.SERIAL],
            timeout=5,
            capture_output=True,
        )
        frame = device.screen()
        gpath = v2_dir / f"sentinel_{tag}_game.png"
        device.write(gpath, frame)
        out["game"] = str(gpath)
    except Exception as exc:
        out["game"] = f"error:{exc}"
    try:
        im = device.inspect_bbc()
        bpath = v2_dir / f"sentinel_{tag}_bbc.png"
        im.save(bpath)
        out["bbc"] = str(bpath)
    except Exception as exc:
        out["bbc"] = f"error:{exc}"
    return out


def _update_patrol_state(**updates) -> None:
    state = read_json(STATE_PATH) if STATE_PATH.exists() else {}
    state.update(updates)
    state["last_check_at"] = _now_iso()
    atomic_json(STATE_PATH, state)


def _emit_alert(event: str, exit_code: int, **details) -> int:
    evidence = _capture_evidence("alert") if event != "stop_requested" else {}
    payload = {
        "timestamp": _now_iso(),
        "event": event,
        "exit_code": exit_code,
        "evidence": evidence,
        **details,
    }
    atomic_json(ALERT_PATH, payload)
    _update_patrol_state(last_state=event, last_alert=payload)
    print(json.dumps(payload, ensure_ascii=False), flush=True)
    return exit_code


def _read_tk_tree(ctl: BBCController, pid: int) -> str | None:
    """Read Tk widget tree via read-only legacy tree op."""
    try:
        channel = ctl.runtime / "p3"
        req = channel / f"{pid}.request"
        reply = channel / f"{pid}.reply"
        lock = channel / f"{pid}.v2-lock"
        lock.touch(exist_ok=False)
        tmp = req.with_suffix(".v2-tmp")
        try:
            if req.exists():
                return None
            reply.unlink(missing_ok=True)
            tmp.write_text("tree", encoding="ascii")
            tmp.rename(req)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if reply.exists():
                    rc, value = reply.read_text(encoding="utf-8").split("\n", 1)
                    return value if rc == "0" else None
                time.sleep(0.05)
            req.unlink(missing_ok=True)
        finally:
            tmp.unlink(missing_ok=True)
            lock.unlink(missing_ok=True)
    except Exception:
        return None
    return None


def _bbc_banner_stopped(ctl: BBCController, pid: int) -> str | None:
    value = _read_tk_tree(ctl, pid)
    if not value:
        return None
    for marker in ("脚本已停止", "请设置好阵容再出战"):
        if marker in value:
            return marker
    return None


def _parse_banner_state(tree_text: str | None) -> tuple[int | None, str | None]:
    """Return (remaining_count_from_banner, stopped_marker)."""
    if not tree_text:
        return None, None
    for marker in ("脚本已停止", "请设置好阵容再出战"):
        if marker in tree_text:
            return None, marker
    m = re.search(r"还剩\s*(\d+)\s*次", tree_text)
    return (int(m.group(1)) if m else None), None


def _dismiss_bbc_dialogs(ctl, pid) -> list[str]:
    """Use the lab controller's visible, PID-scoped #32770 enumeration."""
    titles = []
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        dialogs = ctl.windows.dialogs(pid)
        if not dialogs:
            time.sleep(0.1)
            if not ctl.windows.dialogs(pid):
                return titles
            continue
        for hwnd in dialogs:
            title = w.GetWindowText(hwnd)
            buttons = []

            def collect(child, _):
                if w.GetClassName(child) == "Button" and w.IsWindowVisible(child):
                    buttons.append(child)

            w.EnumChildWindows(hwnd, collect, None)
            if len(buttons) != 1:
                raise RuntimeError(f"ambiguous BBC dialog: {title}")
            child = buttons[0]
            ctrl_id = w.GetDlgCtrlID(child)
            if ctrl_id not in (1, 2):
                raise RuntimeError(f"unexpected BBC control: {ctrl_id}")
            titles.append(title)
            w.PostMessage(child, 0x00F5, 0, 0)
            time.sleep(0.1)
            if hwnd in ctl.windows.dialogs(pid) and w.IsWindow(child):
                w.PostMessage(hwnd, 273, ctrl_id, child)
        time.sleep(0.15)
    raise RuntimeError("BBC dialogs did not clear")


def _is_full_box_candidate_notice(notices: list[str]) -> bool:
    return any(
        classify_notice(msg).kind == "full_box"
        or "WaitTimeOut" in msg
        or "listupdatebtn.png" in msg
        for msg in notices
    )


def _restore_for_tk(hwnd):
    if w.IsIconic(hwnd):
        w.ShowWindow(hwnd, 4)
        time.sleep(0.4)


def _try_auto_sell_and_resume(
    cfg,
    ctl,
    pid,
    *,
    active_pillar: str,
    resume_count: int,
    frame_provider=None,
    clearer_factory=None,
    journal=None,
):
    journal = journal or RuntimeJournal(cfg.runtime)
    with ExitStack() as stack:
        ipc = None
        if frame_provider is None:
            ipc = stack.enter_context(MuMuIpcClient())
            frame_provider = ipc.capture_bgr
        if not detect_full_servant_box_popup(frame_provider()):
            return False, {"reason": "not_full_servant_box"}
        if not active_pillar or not 1 <= resume_count <= 9999 or is_stop_requested(cfg):
            raise RuntimeError("stopped or invalid resume target")
        if ipc is None and clearer_factory is None:
            raise ValueError("injected frames require an offline clearer")
        _dismiss_bbc_dialogs(ctl, pid)
        driver = FastExpSellDriver(cfg, ipc)
        driver.require_popup = True
        clearer = (clearer_factory or FullBoxClearer)(cfg, driver, journal)
        summary = clearer.clear_all_exp(
            active_pillar, max_batches=5, dry_run=False, return_to_pillar=True
        )
    if not (summary.cleared_all and summary.returned_to_pillar):
        raise RuntimeError(f"incomplete auto-sell: {summary}")
    if is_stop_requested(cfg):
        raise RuntimeError("STOP before resume")
    hwnd, current_pid = ctl.verify_lab()
    if current_pid != pid:
        raise RuntimeError("BBC changed during auto-sell")
    _restore_for_tk(hwnd)
    if is_stop_requested(cfg):
        raise RuntimeError("STOP before setting battle count")
    ctl.set_battle_count(resume_count)
    if is_stop_requested(cfg):
        raise RuntimeError("STOP before start")
    ctl.start_and_confirm()
    info = dict(
        batches=summary.batches,
        cards=summary.total_cards,
        pillar=active_pillar,
        resume_count=resume_count,
    )
    journal.log_event("auto_sell_resumed", **info)
    _update_patrol_state(
        last_state="auto_sell_resumed",
        bbc_pid=pid,
        last_remaining_count=resume_count,
        **info,
    )
    return True, info


def watch(
    *,
    interval: float = 15.0,
    stall_sec: float = 360.0,
    low_count: int = 25,
    auto_sell_resume: bool = False,
    pillar: str | None = None,
    resume_count: int | None = None,
) -> int:
    cfg = load_config()
    ctl = BBCController(cfg, validate_lab=lambda _: None)

    last_count: int | None = None
    last_progress = time.monotonic()
    last_heartbeat = 0.0
    ipc_timeouts = 0
    disconnect_streak = 0
    idle_streak = 0

    while True:
        if is_stop_requested(cfg):
            return _emit_alert("stop_requested", 0)

        try:
            hwnd, pid = ctl.verify_lab()
        except Exception as exc:
            return _emit_alert("bbc_missing", 13, error=str(exc))

        notices = []
        try:
            notices = bbc.notices()
        except Exception:
            pass
        if notices:
            notice_texts = [msg for _, msg in notices]
            if auto_sell_resume and _is_full_box_candidate_notice(notice_texts):
                try:
                    target = pillar or next(
                        (p["name"] for p in cfg.pillars if p["enabled_for_raid"]), None
                    )
                    count = (
                        resume_count
                        if resume_count is not None
                        else (
                            last_count if last_count and last_count > low_count else 999
                        )
                    )
                    resumed, _ = _try_auto_sell_and_resume(
                        cfg, ctl, pid, active_pillar=target, resume_count=count
                    )
                    if resumed:
                        last_progress = time.monotonic()
                        idle_streak = 0
                        last_count = count
                        time.sleep(interval)
                        continue
                except Exception as exc:
                    return _emit_alert(
                        "auto_sell_failed",
                        16,
                        pid=pid,
                        error=str(exc),
                        notices=notice_texts,
                        last_count=last_count,
                    )
            return _emit_alert(
                "bbc_notice",
                10,
                pid=pid,
                notices=notice_texts,
                last_count=last_count,
            )

        dialogs = []
        try:
            for dh in ctl.windows.dialogs(pid):
                title = w.GetWindowText(dh)
                body = _read_dialog_text(dh)
                dialogs.append({"hwnd": dh, "title": title, "body": body})
        except Exception:
            pass
        if dialogs:
            return _emit_alert(
                "bbc_dialog",
                10,
                pid=pid,
                dialogs=dialogs,
                last_count=last_count,
            )

        try:
            _restore_for_tk(hwnd)
            st = ctl.status()
            ipc_timeouts = 0
        except Exception as exc:
            ipc_timeouts += 1
            if ipc_timeouts >= 3:
                return _emit_alert(
                    "bbc_ipc_timeout",
                    14,
                    pid=pid,
                    error=str(exc),
                    last_count=last_count,
                )
            time.sleep(interval)
            continue

        if not st.get("connected"):
            disconnect_streak += 1
            if disconnect_streak >= 2:
                return _emit_alert(
                    "mumu_disconnected",
                    15,
                    pid=pid,
                    status=st,
                    last_count=last_count,
                )
            time.sleep(interval)
            continue
        disconnect_streak = 0

        raw_count = st.get("count")
        cur_count = (
            int(raw_count)
            if raw_count is not None and str(raw_count).isdigit()
            else None
        )
        stopped_marker = None
        now = time.monotonic()

        # When the count panel is collapsed, parse remaining count and state from banner
        if cur_count is None or now - last_progress >= 45.0:
            banner_count, stopped_marker = _parse_banner_state(_read_tk_tree(ctl, pid))
            if cur_count is None and banner_count is not None:
                cur_count = banner_count

        if stopped_marker:
            idle_streak += 1
            if idle_streak >= 2:
                return _emit_alert(
                    "bbc_stopped_silently",
                    10,
                    pid=pid,
                    marker=stopped_marker,
                    last_count=last_count,
                )
        else:
            idle_streak = 0

        if cur_count is not None:
            if last_count is None or cur_count != last_count:
                last_count = cur_count
                last_progress = now
            if cur_count <= low_count:
                return _emit_alert(
                    "low_count",
                    12,
                    pid=pid,
                    cur_count=cur_count,
                    threshold=low_count,
                )

        if now - last_progress >= stall_sec:
            return _emit_alert(
                "stall_detected",
                11,
                pid=pid,
                last_count=last_count,
                stalled_seconds=int(now - last_progress),
            )

        if now - last_heartbeat >= 180.0:
            last_heartbeat = now
            _update_patrol_state(
                bbc_pid=pid,
                last_remaining_count=last_count,
                last_state="running",
                sentinel_active=True,
            )

        time.sleep(interval)


def main() -> int:
    parser = argparse.ArgumentParser(description="Zero-token local raid sentinel")
    parser.add_argument("--interval", type=float, default=15.0)
    parser.add_argument("--stall-sec", type=float, default=360.0)
    parser.add_argument("--low-count", type=int, default=25)
    parser.add_argument("--auto-sell-resume", action="store_true")
    parser.add_argument("--pillar")
    parser.add_argument("--resume-count", type=int)
    args = parser.parse_args()
    return watch(
        interval=args.interval,
        stall_sec=args.stall_sec,
        low_count=args.low_count,
        auto_sell_resume=args.auto_sell_resume,
        pillar=args.pillar,
        resume_count=args.resume_count,
    )


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
