"""Small JSON operations for a single, isolated raid worker."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from .bbc_ctl import BBCController
from .box_db import BondOverlay
from .config import (
    DEFAULT_PATH,
    EXCLUDED,
    _normalized,
    atomic_json,
    is_stop_requested,
    load_config,
    read_json,
    write_sanitized_profile,
)
from .mumu_ipc import MuMuIpcClient
from .patrol import load_box


class StopRequested(RuntimeError):
    pass


def guard(cfg):
    if is_stop_requested(cfg):
        raise StopRequested("stop_requested")


def guarded(cfg, fn, *args, **kwargs):
    guard(cfg)
    return fn(*args, **kwargs)


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def patrol_state(cfg):
    path = cfg.runtime / "patrol_state.json"
    return read_json(path) if path.exists() else {}


def update_state(cfg, **fields):
    state = patrol_state(cfg)
    state.update(fields, last_check_at=now())
    atomic_json(cfg.runtime / "patrol_state.json", state)


def record_incident(
    cfg,
    event,
    action,
    servant=None,
    pillar=None,
    active_preset=None,
    state="running",
    remaining_count=999,
    bbc_pid=None,
):
    guard(cfg)
    item = dict(time=now(), event=event, action=action)
    if servant:
        item["servant"] = servant
    data = patrol_state(cfg)
    data.setdefault("incidents_handled", []).append(item)
    data.update(
        last_check_at=item["time"],
        last_state=state,
        last_remaining_count=remaining_count,
    )
    for key, value in (
        ("active_pillar", pillar),
        ("active_preset", active_preset),
        ("bbc_pid", bbc_pid),
    ):
        if value is not None:
            data[key] = value
    guarded(cfg, atomic_json, cfg.runtime / "patrol_state.json", data)
    return {"ok": True, **item}


def excluded(cfg):
    return {s.svt_id for s in cfg.bond_policy.backline_exclude} | {
        row[0] for row in EXCLUDED
    }


def mark_bond(cfg, svt_id, rank, cap=None):
    guard(cfg)
    if (
        svt_id <= 0
        or svt_id in excluded(cfg)
        or (cap is not None and not 10 <= cap <= 15)
    ):
        raise ValueError("invalid servant or cap")
    overlay = BondOverlay(cfg.runtime / "bond_overlay.json")
    guarded(cfg, overlay.mark_max_bond, svt_id, rank)
    if cap and cap > 10:
        guarded(cfg, overlay.record_dreamfire_used, svt_id, cap)
    return dict(ok=True, svt_id=svt_id, **overlay.get(svt_id))


def compute_candidates(
    cfg,
    box_db=None,
    max_bond=7,
    max_cost=16,
    exclude_ids=(),
    limit=25,
    include_whitelist=False,
    sort="bond",
):
    db = box_db if box_db is not None else load_box(cfg)
    blocked = excluded(cfg) | set(exclude_ids)
    if not include_whitelist:
        blocked.update(s.svt_id for s in cfg.bond_policy.dreamfire_whitelist)
    rows = []
    active = db.active_levels
    for sid, s in db.servants.items():
        rank, cap = s.effective_bond_rank, s.effective_bond_cap
        if (
            sid in blocked
            or rank > max_bond
            or rank >= cap
            or s.cost > max_cost
            or (s.in_storage and sid not in active)
        ):
            continue
        meta = db.servant_info.get(sid, {})
        level = active.get(sid, s.lv)
        row = dict(
            svt_id=sid,
            name=s.name,
            star=s.star,
            cost=s.cost,
            bond_rank=rank,
            bond_cap=cap,
            lv=level[0] if isinstance(level, tuple) else level,
        )
        for key in ("class_name", "traits", "alignment", "gender"):
            if key in meta:
                row[key] = meta[key]
        rows.append(row)

    def order(row):
        bond, cost = row["bond_rank"], -row["cost"]
        return (
            (bond, cost, row["svt_id"])
            if sort == "bond"
            else (cost, bond, row["svt_id"])
        )

    return sorted(rows, key=order)[: max(0, limit)]


def controller(cfg, bbc_ctl=None):
    guard(cfg)
    return (
        bbc_ctl
        if bbc_ctl is not None
        else BBCController(cfg, validate_lab=lambda _: None)
    )


def connect(cfg, ctl):
    from . import sentinel

    hwnd, pid = guarded(cfg, ctl.verify_lab)
    guarded(cfg, sentinel._restore_for_tk, hwnd)
    return pid


def status(cfg, bbc_ctl=None):
    if is_stop_requested(cfg):
        return dict(ok=False, stop_requested=True)
    from . import sentinel

    ctl = controller(cfg, bbc_ctl)
    pid = connect(cfg, ctl)
    st = guarded(cfg, ctl.status)
    tree = guarded(cfg, sentinel._read_tk_tree, ctl, pid)
    rem, stopped = sentinel._parse_banner_state(tree)
    # BBCController.status already calls windows.bbc.notices().
    notices = (
        st["notices"] if "notices" in st else guarded(cfg, ctl.windows.bbc.notices)
    )
    dialogs = guarded(cfg, ctl.windows.dialogs, pid)
    return dict(
        ok=True,
        pid=pid,
        connected=st.get("connected"),
        panel_open=st.get("panel_open"),
        count=st.get("count"),
        banner_rem=rem,
        banner_stopped=stopped,
        banner_readable=bool(tree),
        notices=notices,
        dialogs=dialogs,
        stop_requested=is_stop_requested(cfg),
    )


def running(st):
    return (
        not st.get("stop_requested")
        and st.get("connected") is True
        and st.get("notices") == []
        and st.get("dialogs") == []
        and st.get("banner_readable", True)
        and st.get("banner_stopped") is None
    )


def _parse_round1_skills(raw):
    items = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(items, list):
        raise ValueError("round1_skills must be a JSON list")
    cleaned = []
    for item in items:
        if isinstance(item, int) and not isinstance(item, bool) and 1 <= item <= 12:
            cleaned.append(item)
        elif (
            isinstance(item, list)
            and len(item) == 2
            and all(isinstance(v, int) and not isinstance(v, bool) for v in item)
            and 1 <= item[0] <= 12
            and 1 <= item[1] <= 3
        ):
            cleaned.append([item[0], item[1]])
        else:
            raise ValueError(f"invalid round1 skill entry: {item!r}")
    return cleaned


def sync_profile(
    cfg,
    blueprint: Path,
    slot1: str | None = None,
    slot3: str | None = None,
    round1_skills: str | list | None = None,
    mode: str = "continuous",
    out_name: str | None = None,
    *,
    bbc_ctl=None,
    box_db=None,
    sleep_fn=time.sleep,
) -> dict:
    from . import sentinel

    guard(cfg)
    blueprint = Path(blueprint)
    if mode not in ("continuous", "trial") or not blueprint.is_file():
        raise ValueError("invalid mode or missing blueprint")
    data = read_json(blueprint)
    if not isinstance(data, dict):
        raise ValueError("expected BBC object")
    db = box_db
    for key, value in (("servant_0_name", slot1), ("servant_2_name", slot3)):
        if value is not None:
            if db is None:
                db = guarded(cfg, load_box, cfg)
            value = value.strip()
            sid = db.resolve_servant_id(value)
            if sid is None and value in db.servant_info:
                sid = value
            if not value or sid not in db.servant_info or sid in excluded(cfg):
                raise ValueError(f"unknown or excluded servant: {value}")
            data[key] = db.servant_info[sid].get(
                "name", value if sid == value else None
            )
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise ValueError(f"missing {key}")
    if round1_skills is not None:
        data["round1_turn0_skill"] = _parse_round1_skills(round1_skills)

    profiles = cfg.runtime / "profiles"
    name = out_name or f"{blueprint.stem}-live.json"
    if (profiles / name).resolve() == blueprint.resolve():
        raise ValueError("cannot overwrite blueprint")
    guarded(cfg, profiles.mkdir, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=profiles) as tmp:
        src = Path(tmp) / "source.json"
        guarded(cfg, atomic_json, src, data)
        profile = guarded(
            cfg, write_sanitized_profile, src, cfg, name, battle_mode=mode
        )

    ctl = controller(cfg, bbc_ctl)
    pid = connect(cfg, ctl)
    if guarded(cfg, ctl.windows.dialogs, pid):
        guarded(cfg, sentinel._dismiss_bbc_dialogs, ctl, pid)
        sleep_fn(0.3)
    guarded(cfg, ctl.load_profile, profile)
    sleep_fn(1.5)
    guard(cfg)
    return dict(
        ok=True,
        profile=str(profile),
        mode=mode,
        servant_0_name=data["servant_0_name"],
        servant_1_name=data.get("servant_1_name"),
        servant_2_name=data["servant_2_name"],
        round1_turn0_skill=data.get("round1_turn0_skill"),
    )


def _read_bbc_dialog(hwnd):
    import win32gui as w

    lines, buttons = [], []

    def collect(child, _):
        if not w.IsWindowVisible(child):
            return
        kind = w.GetClassName(child)
        if kind == "Static":
            lines.append(w.GetWindowText(child))
        elif kind == "Button" and w.IsWindowEnabled(child):
            buttons.append((child, w.GetDlgCtrlID(child), w.GetWindowText(child)))

    w.EnumChildWindows(hwnd, collect, None)
    return w.GetWindowText(hwnd), "\n".join(lines), buttons


def _click_bbc_button(hwnd):
    import win32gui

    win32gui.PostMessage(hwnd, 0x00F5, 0, 0)


def _party_matches(body):
    lines = body.splitlines()
    for marker in (r"(?<!\d)2号位", "御主装备"):
        rows = [line for line in lines if re.search(marker, line)]
        if (
            len(rows) != 1
            or len(re.findall(r"\d+号位|御主装备", rows[0])) != 1
            or "符合" not in rows[0]
            or re.search(r"[不未]\s*符合", rows[0])
        ):
            return False
    return True


def confirm_bbc_dialog(
    cfg,
    only_party_mismatch: bool = True,
    *,
    bbc_ctl=None,
    dialog_reader=None,
    button_clicker=None,
    sleep_fn=time.sleep,
) -> dict:
    guard(cfg)
    ctl = controller(cfg, bbc_ctl)
    pid = connect(cfg, ctl)
    dialogs = []
    for hwnd in guarded(cfg, ctl.windows.dialogs, pid):
        info = guarded(cfg, dialog_reader or _read_bbc_dialog, hwnd)
        if isinstance(info, dict):
            title, body, buttons = info["title"], info["body"], info["buttons"]
        else:
            title, body, buttons = info
        if isinstance(body, list):
            body = "\n".join(body)
        dialogs.append(dict(hwnd=hwnd, title=title, body=body, buttons=buttons))
    if not dialogs:
        return dict(ok=True, confirmed=False, dialogs=[])

    # Validate the entire set before posting even one click.
    targets = []
    for dialog in dialogs:
        ok = [
            h
            for h, cid, label in dialog["buttons"]
            if cid == 1 and label.strip().replace("&", "").upper() in ("OK", "确定")
        ]
        if (
            not only_party_mismatch
            or dialog["title"] != "队伍配置错误！"
            or not _party_matches(dialog["body"])
            or len(ok) != 1
        ):
            return dict(ok=False, confirmed=False, dialogs=dialogs)
        targets.append(ok[0])
    guarded(cfg, button_clicker or _click_bbc_button, targets[0])
    sleep_fn(1.0)
    guard(cfg)
    return dict(ok=True, confirmed=True, title=dialogs[0]["title"], body=dialogs[0]["body"])


def _match_dreamfire_whitelist(cfg, token):
    if token is None:
        return None
    text = str(token).strip()
    if not text:
        return None
    norm = _normalized(text)
    for entry in cfg.bond_policy.dreamfire_whitelist:
        if text == str(entry.svt_id) or norm in (
            _normalized(entry.name),
            _normalized(entry.alias),
        ):
            return entry
    return None


def bbc_resume(
    cfg,
    count=999,
    dreamfire_slot=6,
    dreamfire_count=0,
    dreamfire_servant=None,
    ignore_bond_slot=6,
    ignore_bond=1,
    ignore_bond_servant=None,
    verify_sec=5.0,
    dismiss_dialogs=False,
    *,
    bbc_ctl=None,
    sleep_fn=time.sleep,
):
    from . import sentinel

    guard(cfg)
    if (
        not 1 <= count <= 9999
        or not math.isfinite(verify_sec)
        or verify_sec < 0
        or not 1 <= dreamfire_slot <= 6
        or not 0 <= dreamfire_count <= 4
        or not 1 <= ignore_bond_slot <= 6
    ):
        raise ValueError("invalid count, wait or unsafe slot policy")
    if dreamfire_count > 0:
        if dreamfire_slot == 6:
            raise ValueError("slot 6 Mash is already bond 15; dreamfire forbidden")
        entry = _match_dreamfire_whitelist(cfg, dreamfire_servant)
        if entry is None or entry.svt_id == 800100:
            raise ValueError("dreamfire requires a non-Mash whitelisted servant")
        overlay = BondOverlay(cfg.runtime / "bond_overlay.json").get(entry.svt_id)
        if overlay.get("cap", 10) >= 15 or overlay.get("rank", 0) >= 15:
            raise ValueError("whitelisted servant already at bond 15 cap")
    if ignore_bond_slot == 6:
        if not bool(ignore_bond):
            raise ValueError("slot 6 Mash must keep ignore_bond enabled")
    elif bool(ignore_bond):
        entry = _match_dreamfire_whitelist(cfg, ignore_bond_servant)
        if entry is None or entry.svt_id == 800100:
            raise ValueError("non-slot-6 ignore_bond requires a whitelisted servant")
        overlay = BondOverlay(cfg.runtime / "bond_overlay.json").get(entry.svt_id)
        if overlay.get("rank", 0) < 15:
            raise ValueError("non-slot-6 ignore_bond requires confirmed bond 15")
    ctl = controller(cfg, bbc_ctl)
    pid = connect(cfg, ctl)
    if dismiss_dialogs:
        guarded(cfg, sentinel._dismiss_bbc_dialogs, ctl, pid)
    guarded(cfg, ctl.set_battle_count, count)
    guarded(cfg, ctl.set_dreamfire, 6, 0)
    if dreamfire_slot != 6:
        guarded(cfg, ctl.set_dreamfire, dreamfire_slot, dreamfire_count)
    guarded(cfg, ctl.set_ignore_bond, 6, True)
    if ignore_bond_slot != 6:
        guarded(cfg, ctl.set_ignore_bond, ignore_bond_slot, bool(ignore_bond))
    guarded(
        cfg,
        ctl.start_and_confirm,
        verify_dialog_fn=lambda _: not is_stop_requested(cfg),
    )
    sleep_fn(verify_sec)
    st = status(cfg, ctl)
    st["ok"] = running(st)
    return st


def _point(x, y):
    if not (0 <= x < 1280 and 0 <= y < 720):
        raise ValueError("outside 1280x720")


def tap(cfg, x, y, sleep=0.5, *, ipc_factory=MuMuIpcClient):
    _point(x, y)
    if not math.isfinite(sleep) or sleep < 0:
        raise ValueError("negative sleep")
    with guarded(cfg, ipc_factory) as ipc:
        guarded(cfg, ipc.tap, x, y, delay_sec=sleep)
    return dict(ok=True, action="tap", x=x, y=y)


def swipe(
    cfg, x1, y1, x2, y2, duration_ms=400, sleep=0.5, *, ipc_factory=MuMuIpcClient
):
    _point(x1, y1)
    _point(x2, y2)
    if duration_ms <= 0 or not math.isfinite(sleep) or sleep < 0:
        raise ValueError("invalid timing")
    with guarded(cfg, ipc_factory) as ipc:
        guarded(
            cfg,
            ipc.swipe,
            x1,
            y1,
            x2,
            y2,
            duration_sec=duration_ms / 1000,
            delay_sec=sleep,
            stop_fn=lambda: is_stop_requested(cfg),
        )
    guard(cfg)
    return dict(
        ok=True, action="swipe", x1=x1, y1=y1, x2=x2, y2=y2, duration_ms=duration_ms
    )


def capture(
    cfg,
    tag="latest",
    out_dir=None,
    *,
    ipc_factory=MuMuIpcClient,
    screen_fn=None,
    bbc_ctl=None,
    inspect_fn=None,
):
    guard(cfg)
    if not re.fullmatch(r"[\w.-]+", tag):
        raise ValueError("invalid capture tag")
    directory = Path(out_dir or cfg.runtime / "supervisor").resolve()
    directory.mkdir(parents=True, exist_ok=True)
    game = directory / f"capture_{tag}_game.png"
    bbc = directory / f"capture_{tag}_bbc.png"
    result = dict(game=None, bbc=None)
    try:
        try:
            with guarded(cfg, ipc_factory) as ipc:
                frame = guarded(cfg, ipc.capture_bgr)
        except StopRequested:
            raise
        except Exception:
            if screen_fn is None:
                import device

                screen_fn = device.screen
            frame = guarded(cfg, screen_fn)
        import cv2

        encoded, png = cv2.imencode(".png", frame)
        if not encoded:
            raise ValueError("PNG encoding failed")
        guarded(cfg, game.write_bytes, png.tobytes())
        result["game"] = str(game)
    except StopRequested:
        raise
    except Exception as exc:
        result["game_error"] = str(exc)
    try:
        guarded(cfg, controller(cfg, bbc_ctl).verify_lab)
        if inspect_fn is None:
            import device

            inspect_fn = device.inspect_bbc
        picture = guarded(cfg, inspect_fn)
        guarded(cfg, picture.save, bbc)
        result["bbc"] = str(bbc)
    except StopRequested:
        raise
    except Exception as exc:
        result["bbc_error"] = str(exc)
    result["ok"] = bool(result["game"] and result["bbc"])
    return result


def parser():
    root = argparse.ArgumentParser()
    subs = root.add_subparsers(required=True)

    def command(fn):
        p = subs.add_parser(fn.__name__.replace("_", "-").removeprefix("compute-"))
        p.add_argument("--config", type=Path, default=DEFAULT_PATH)
        p.set_defaults(fn=fn)
        return p

    command(status)
    p = command(sync_profile)
    p.add_argument("--blueprint", type=Path, required=True)
    p.add_argument("--slot1")
    p.add_argument("--slot3")
    p.add_argument("--round1-skills")
    p.add_argument("--mode", choices=("continuous", "trial"), default="continuous")
    p.add_argument("--out-name")
    p = command(confirm_bbc_dialog)
    p.add_argument("--only-party-mismatch", action="store_true", default=True)
    p = command(capture)
    p.add_argument("--tag", default="latest")
    p.add_argument("--out-dir", type=Path)
    for fn, points in ((tap, "x y"), (swipe, "x1 y1 x2 y2")):
        p = command(fn)
        for point in points.split():
            p.add_argument(point, type=int)
        p.add_argument("--sleep", type=float, default=0.5)
    p.add_argument("--duration-ms", type=int, default=400)
    p = command(compute_candidates)
    p.add_argument("--max-bond", type=int, default=7)
    p.add_argument("--max-cost", type=int, default=16)
    p.add_argument("--limit", type=int, default=25)
    p.add_argument(
        "--exclude-ids", type=lambda x: [int(i) for i in x.split(",") if i], default=()
    )
    p.add_argument("--include-whitelist", action="store_true")
    p.add_argument("--sort", choices=["bond", "cost"], default="bond")
    p = command(mark_bond)
    p.add_argument("svt_id", type=int)
    p.add_argument("rank", type=int)
    p.add_argument("--cap", type=int)
    p = command(bbc_resume)
    p.add_argument("--count", type=int, default=999)
    p.add_argument("--dreamfire-slot", type=int, default=6)
    p.add_argument("--dreamfire-count", type=int, default=0)
    p.add_argument("--dreamfire-servant")
    p.add_argument("--ignore-bond-slot", type=int, default=6)
    p.add_argument("--ignore-bond", type=int, choices=[0, 1], default=1)
    p.add_argument("--ignore-bond-servant")
    p.add_argument("--verify-sec", type=float, default=5.0)
    p.add_argument("--dismiss-dialogs", action="store_true")
    p = command(record_incident)
    for name in ("event", "action", "servant", "pillar", "active-preset"):
        p.add_argument("--" + name, required=name in ("event", "action"))
    p.add_argument("--state", default="running")
    p.add_argument("--remaining-count", type=int, default=999)
    p.add_argument("--bbc-pid", type=int)
    return root


def configure_cli_streams():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv=None, **dependencies):
    configure_cli_streams()
    args = vars(parser().parse_args(argv))
    try:
        cfg = load_config(args.pop("config"))
        fn = args.pop("fn")
        result = fn(cfg, **args, **dependencies)
    except Exception as exc:
        result = dict(ok=False, error=str(exc))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if isinstance(result, list) or result["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
