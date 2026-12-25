"""Offline only. No worker, emulator, lab window or production runtime."""

import io
import json
import os
import subprocess
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import numpy as np
import pytest
from PIL import Image

from guardian_v2 import CodexSupervisor, SupervisorConfig, default_config, sentinel
from guardian_v2 import codex_supervisor as sup, raid_ops as ops, config
from guardian_v2.box_db import BoxDB, BondOverlay, ServantRecord


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    cfg = default_config()
    cfg.runtime_dir = str(tmp_path / "runtime/v2")
    cfg.runtime.mkdir(parents=True)
    c = SupervisorConfig(
        config_path=tmp_path / "raid.json",
        work_dir=tmp_path,
        once=True,
        incident_dir=cfg.runtime / "supervisor",
        escalation_path=cfg.runtime / "supervisor_escalation.json",
        run_codex_script=tmp_path / "fake.ps1",
        takeover_note="fixture",
    )
    config.atomic_json(c.config_path, asdict(cfg))
    ops.update_state(
        cfg, active_pillar="狂柱子", keep=True, incidents_handled=list(range(8))
    )
    ctl = Mock()
    ctl.verify_lab.return_value = (11, 22)
    ctl.status.return_value = dict(
        connected=True, panel_open=True, count="999", notices=[]
    )
    ctl.windows.dialogs.return_value = []
    monkeypatch.setattr(sentinel, "_restore_for_tk", Mock())
    monkeypatch.setattr(sentinel, "_read_tk_tree", Mock(return_value="还剩 99 次"))
    monkeypatch.setattr(sentinel, "_dismiss_bbc_dialogs", Mock())
    monkeypatch.setattr(
        ops, "BBCController", Mock(side_effect=AssertionError("real controller"))
    )
    monkeypatch.setattr(
        sup.subprocess, "Popen", Mock(side_effect=AssertionError("real process"))
    )
    return SimpleNamespace(cfg=cfg, c=c, ctl=ctl, stop=cfg.runtime / "STOP")


def test_cli_status_resume_and_diagnostics(env, capsys):
    args = ["--config", str(env.c.config_path)]
    assert ops.main(["status", *args], bbc_ctl=env.ctl) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["pid"] == 22 and data["banner_rem"] == 99 and not data["stop_requested"]
    sentinel._restore_for_tk.assert_called_once_with(11)
    wait = Mock()
    assert (
        ops.main(
            ["bbc-resume", "--count", "1", "--dismiss-dialogs", *args],
            bbc_ctl=env.ctl,
            sleep_fn=wait,
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["ok"]
    sentinel._dismiss_bbc_dialogs.assert_called_once_with(env.ctl, 22)
    env.ctl.set_battle_count.assert_called_once_with(1)
    env.ctl.set_dreamfire.assert_called_once_with(6, 0)
    env.ctl.set_ignore_bond.assert_called_once_with(6, True)
    env.ctl.start_and_confirm.assert_called_once()
    wait.assert_called_once_with(5.0)
    sentinel._read_tk_tree.return_value = "脚本已停止"
    assert ops.main(["bbc-resume", *args], bbc_ctl=env.ctl, sleep_fn=wait) == 2
    assert json.loads(capsys.readouterr().out)["banner_stopped"]


@pytest.mark.parametrize(
    "options",
    [
        dict(count=0),
        dict(ignore_bond=0),
        dict(dreamfire_count=1),
        dict(dreamfire_slot=1, dreamfire_count=1),
        dict(dreamfire_slot=1, dreamfire_count=1, dreamfire_servant="亚历山大"),
        dict(dreamfire_slot=1, dreamfire_count=1, dreamfire_servant="玛修"),
        dict(dreamfire_slot=1, dreamfire_count=5, dreamfire_servant="奥伯龙"),
        dict(ignore_bond_slot=1, ignore_bond=1),
        dict(ignore_bond_slot=1, ignore_bond=1, ignore_bond_servant="奥伯龙"),
    ],
)
def test_slot_redlines(env, options):
    with pytest.raises(ValueError):
        ops.bbc_resume(env.cfg, bbc_ctl=env.ctl, **options)
    env.ctl.verify_lab.assert_not_called()


def test_oberon_whitelisted_dreamfire_and_post_b15_ignore(env, capsys):
    args = ["--config", str(env.c.config_path)]
    wait = Mock()
    assert (
        ops.main(
            [
                "bbc-resume",
                "--count",
                "999",
                "--dreamfire-slot",
                "1",
                "--dreamfire-count",
                "3",
                "--dreamfire-servant",
                "奥伯龙",
                *args,
            ],
            bbc_ctl=env.ctl,
            sleep_fn=wait,
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["ok"]
    assert env.ctl.set_dreamfire.call_args_list == [((6, 0),), ((1, 3),)]
    env.ctl.set_ignore_bond.assert_called_once_with(6, True)

    # Once Oberon reaches B15/15, further dreamfire is blocked, and slot 1 ignore_bond is allowed.
    ops.mark_bond(env.cfg, 2800100, 15, cap=15)
    with pytest.raises(ValueError):
        ops.bbc_resume(
            env.cfg,
            bbc_ctl=env.ctl,
            dreamfire_slot=1,
            dreamfire_count=1,
            dreamfire_servant="奥伯龙",
            sleep_fn=wait,
        )
    env.ctl.set_dreamfire.reset_mock()
    env.ctl.set_ignore_bond.reset_mock()
    res = ops.bbc_resume(
        env.cfg,
        bbc_ctl=env.ctl,
        dreamfire_slot=1,
        dreamfire_count=0,
        ignore_bond_slot=1,
        ignore_bond=1,
        ignore_bond_servant="2800100",
        sleep_fn=wait,
    )
    assert res["ok"]
    assert env.ctl.set_dreamfire.call_args_list == [((6, 0),), ((1, 0),)]
    assert env.ctl.set_ignore_bond.call_args_list == [((6, True),), ((1, True),)]

    # Clearing slot 1 ignore_bond when switching away is always allowed while slot 6 stays True.
    env.ctl.set_ignore_bond.reset_mock()
    res2 = ops.bbc_resume(
        env.cfg,
        bbc_ctl=env.ctl,
        ignore_bond_slot=1,
        ignore_bond=0,
        sleep_fn=wait,
    )
    assert res2["ok"]
    assert env.ctl.set_ignore_bond.call_args_list == [((6, True),), ((1, False),)]


@pytest.fixture
def blueprint(env):
    path = env.cfg.runtime / "blueprints" / "raid.json"
    config.atomic_json(
        path,
        dict(
            servant_0_name="甲",
            servant_1_name="恩奇都",
            servant_2_name="乙",
            saintQuartz=1,
        ),
    )
    return path


def test_sync_profile_cli(env, blueprint, capsys):
    original = blueprint.read_bytes()
    db = BoxDB(BondOverlay(env.cfg.runtime / "bond_overlay.json"))
    db.servant_info.update({1: {"name": "丙"}, 2: {"name": "丁"}})
    db.aliases["别名"] = 1
    env.ctl.windows.dialogs.return_value = [99]
    waits = []
    assert (
        ops.main(
            [
                "sync-profile",
                "--blueprint",
                str(blueprint),
                "--config",
                str(env.c.config_path),
                "--slot1",
                "别名",
                "--slot3",
                "2",
                "--mode",
                "trial",
                "--out-name",
                "test.json",
            ],
            bbc_ctl=env.ctl,
            box_db=db,
            sleep_fn=waits.append,
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    path = env.cfg.runtime / "profiles" / "test.json"
    assert result == dict(
        ok=True,
        profile=str(path),
        mode="trial",
        servant_0_name="丙",
        servant_1_name="恩奇都",
        servant_2_name="丁",
        round1_turn0_skill=None,
    )
    data = config.read_json(path)
    assert data["saintQuartz"] == data["clearAP"] == 0
    assert data["servant_0_name"] == "丙" and data["servant_2_name"] == "丁"
    assert list(path.parent.iterdir()) == [path] and blueprint.read_bytes() == original
    sentinel._dismiss_bbc_dialogs.assert_called_once_with(env.ctl, 22)
    env.ctl.load_profile.assert_called_once_with(path)
    assert waits == [0.3, 1.5]


def test_sync_single_slot(env, blueprint):
    db = Mock(servant_info={"丙": {}})
    db.resolve_servant_id.return_value = None
    result = ops.sync_profile(
        env.cfg, blueprint, slot3="丙", box_db=db, bbc_ctl=env.ctl, sleep_fn=Mock()
    )
    assert result["servant_0_name"] == "甲" and result["servant_2_name"] == "丙"
    assert Path(result["profile"]).name == "raid-live.json"
    assert config.read_json(result["profile"])["clearAP"] == 1
    sentinel._dismiss_bbc_dialogs.assert_not_called()


def test_sync_round1_skills(env, blueprint):
    db = Mock(servant_info={"丙": {}})
    db.resolve_servant_id.return_value = None
    result = ops.sync_profile(
        env.cfg,
        blueprint,
        slot1="丙",
        round1_skills="[3, 4, 6, [11, 2]]",
        box_db=db,
        bbc_ctl=env.ctl,
        sleep_fn=Mock(),
    )
    assert result["round1_turn0_skill"] == [3, 4, 6, [11, 2]]
    assert config.read_json(result["profile"])["round1_turn0_skill"] == [3, 4, 6, [11, 2]]
    for bad in ("{}", "[0]", "[13]", "[[11, 4]]", "[true]"):
        with pytest.raises(ValueError):
            ops.sync_profile(
                env.cfg,
                blueprint,
                round1_skills=bad,
                box_db=db,
                bbc_ctl=env.ctl,
                sleep_fn=Mock(),
            )


def test_sync_invalid(env, blueprint):
    db = BoxDB(BondOverlay(env.cfg.runtime / "bond_overlay.json"))
    db.servant_info[202000] = {"name": "弓凛"}
    for options in (
        dict(mode="bad"),
        dict(slot1="unknown"),
        dict(slot3="202000"),
        dict(out_name="../escape.json"),
    ):
        with pytest.raises(ValueError):
            ops.sync_profile(env.cfg, blueprint, box_db=db, bbc_ctl=env.ctl, **options)
    for data in (
        [],
        {"servant_0_name": None, "servant_2_name": "乙"},
        {"servant_0_name": "甲", "servant_2_name": "乙", "apple": "圣晶石"},
    ):
        config.atomic_json(blueprint, data)
        with pytest.raises(ValueError):
            ops.sync_profile(env.cfg, blueprint, bbc_ctl=env.ctl)
    env.ctl.verify_lab.assert_not_called()


PARTY = "队伍配置错误！"
MATCH = "1号位不符合\n2号位助战符合\n御主装备符合"


@pytest.mark.parametrize("label", ["OK", "确定"])
def test_confirm_dialog(env, label):
    click, wait = Mock(), Mock()
    read = Mock(return_value=(PARTY, MATCH, [(8, 1, label), (9, 2, "取消")]))
    deps = dict(
        bbc_ctl=env.ctl, dialog_reader=read, button_clicker=click, sleep_fn=wait
    )
    assert ops.confirm_bbc_dialog(env.cfg, **deps) == dict(
        ok=True, confirmed=False, dialogs=[]
    )
    read.assert_not_called()
    env.ctl.windows.dialogs.return_value = [77]
    assert ops.confirm_bbc_dialog(env.cfg, **deps) == dict(
        ok=True, confirmed=True, title=PARTY, body=MATCH
    )
    read.assert_called_once_with(77)
    click.assert_called_once_with(8)
    wait.assert_called_once_with(1.0)


@pytest.mark.parametrize(
    "title,body,buttons",
    [
        ("未知", MATCH, [(8, 1, "OK")]),
        (PARTY, "2号位不符合\n御主装备符合", [(8, 1, "确定")]),
        (PARTY, "2号位符合\n御主装备不符合", [(8, 1, "确定")]),
        (PARTY, "2号位符合", [(8, 1, "确定")]),
        (PARTY, "2号位未知 御主装备符合", [(8, 1, "确定")]),
        (PARTY, MATCH, [(8, 2, "取消")]),
    ],
)
def test_confirm_refuses_mixed_dialogs(env, capsys, title, body, buttons):
    env.ctl.windows.dialogs.return_value = [77, 78]
    read = Mock(side_effect=[(PARTY, MATCH, [(7, 1, "OK")]), (title, body, buttons)])
    click = Mock()
    assert (
        ops.main(
            [
                "confirm-bbc-dialog",
                "--only-party-mismatch",
                "--config",
                str(env.c.config_path),
            ],
            bbc_ctl=env.ctl,
            dialog_reader=read,
            button_clicker=click,
            sleep_fn=Mock(),
        )
        == 2
    )
    result = json.loads(capsys.readouterr().out)
    assert not result["confirmed"] and len(result["dialogs"]) == 2
    click.assert_not_called()


def test_stop_before_profile_load_and_dialog_click(env, blueprint):
    env.ctl.windows.dialogs.return_value = [77]
    with pytest.raises(ops.StopRequested):
        ops.sync_profile(
            env.cfg, blueprint, bbc_ctl=env.ctl, sleep_fn=lambda _: env.stop.touch()
        )
    env.ctl.load_profile.assert_not_called()
    env.stop.unlink()
    click = Mock()

    def read(hwnd):
        env.stop.touch()
        return PARTY, MATCH, [(7, 1, "OK")]

    with pytest.raises(ops.StopRequested):
        ops.confirm_bbc_dialog(
            env.cfg, bbc_ctl=env.ctl, dialog_reader=read, button_clicker=click
        )
    click.assert_not_called()


def test_stop_every_operation(env):
    env.stop.touch()
    factory = Mock()
    assert ops.status(env.cfg, env.ctl)["stop_requested"]
    for fn in (
        lambda: ops.tap(env.cfg, 0, 0, ipc_factory=factory),
        lambda: ops.swipe(env.cfg, 0, 0, 1, 1, ipc_factory=factory),
        lambda: ops.capture(env.cfg, ipc_factory=factory, bbc_ctl=env.ctl),
        lambda: ops.bbc_resume(env.cfg, bbc_ctl=env.ctl),
        lambda: ops.sync_profile(env.cfg, Path("missing"), bbc_ctl=env.ctl),
        lambda: ops.confirm_bbc_dialog(env.cfg, bbc_ctl=env.ctl),
        lambda: ops.mark_bond(env.cfg, 1, 10),
        lambda: ops.record_incident(env.cfg, "x", "y"),
    ):
        with pytest.raises(ops.StopRequested):
            fn()
    factory.assert_not_called()
    env.ctl.verify_lab.assert_not_called()
    assert not (env.cfg.runtime / "bond_overlay.json").exists()
    assert len(ops.patrol_state(env.cfg)["incidents_handled"]) == 8


def test_mid_resume_stop(env):
    env.ctl.set_battle_count.side_effect = lambda count: env.stop.touch()
    with pytest.raises(ops.StopRequested):
        ops.bbc_resume(env.cfg, bbc_ctl=env.ctl)
    env.ctl.set_dreamfire.assert_not_called()
    env.ctl.start_and_confirm.assert_not_called()


def test_touch(env):
    factory = MagicMock()
    ipc = factory.return_value.__enter__.return_value
    for x, y in [(-1, 0), (0, -1), (1280, 0), (0, 720)]:
        with pytest.raises(ValueError):
            ops.tap(env.cfg, x, y, ipc_factory=factory)
        with pytest.raises(ValueError):
            ops.swipe(env.cfg, 0, 0, x, y, ipc_factory=factory)
    factory.assert_not_called()
    ops.tap(env.cfg, 1279, 719, ipc_factory=factory)
    ipc.tap.assert_called_once_with(1279, 719, delay_sec=0.5)
    ops.swipe(env.cfg, 1, 2, 3, 4, 300, 0, ipc_factory=factory)
    kwargs = ipc.swipe.call_args.kwargs
    assert kwargs["duration_sec"] == 0.3 and not kwargs["stop_fn"]()
    env.stop.touch()
    assert kwargs["stop_fn"]()


@pytest.mark.parametrize("fallback", [True, False])
def test_capture(env, fallback):
    ipc = MagicMock()
    frame = np.zeros((4, 5, 3), dtype=np.uint8)
    frame[0, 0] = [0, 0, 255]
    screen = Mock(return_value=frame)
    if fallback:
        ipc.side_effect = OSError("unavailable")
    else:
        ipc.return_value.__enter__.return_value.capture_bgr.return_value = frame
    result = ops.capture(
        env.cfg,
        tag="try",
        ipc_factory=ipc,
        screen_fn=screen,
        inspect_fn=lambda: Image.new("RGB", (3, 4)),
        bbc_ctl=env.ctl,
    )
    assert result["ok"] and screen.called == fallback
    assert Path(result["game"]).is_absolute() and Path(result["bbc"]).is_file()
    with Image.open(result["game"]) as image:
        assert image.getpixel((0, 0)) == (255, 0, 0)
    with pytest.raises(ValueError):
        ops.capture(env.cfg, tag="../bad", ipc_factory=ipc, bbc_ctl=env.ctl)


def test_candidates_and_overlay(env, capsys):
    db = BoxDB(BondOverlay(env.cfg.runtime / "bond_overlay.json"))
    for sid in [1, 2, 3, 4, 5, 6, 7, 8, 202000, 704700, 1001800, 2801100, 2800100]:
        db.servants[sid] = ServantRecord(
            sid, str(sid), 5, db.overlay, in_storage=False, bond_rank=7
        )
    db.servants[1].star = 3
    db.servants[1].bond_rank = 1
    db.servants[2].in_storage = db.servants[3].in_storage = True
    db.active_levels[3] = (62, 2, (1, 2, 3))
    db.servants[4].bond_rank = 8
    db.servants[5].bond_cap = 7
    db.servant_info[3] = dict(
        class_name="Saber", traits=["善"], gender="F", alignment="秩序"
    )
    ops.mark_bond(env.cfg, 6, 10, 11)
    db.overlay.data = BondOverlay(db.overlay.path).data
    assert db.overlay.get(6) == {"rank": 10, "cap": 11}
    with pytest.raises(ValueError):
        ops.mark_bond(env.cfg, 202000, 10)
    assert (
        ops.main(
            ["candidates", "--config", str(env.c.config_path), "--exclude-ids", "7,8"],
            box_db=db,
        )
        == 0
    )
    rows = json.loads(capsys.readouterr().out)
    assert [r["svt_id"] for r in rows] == [1, 3]
    assert rows[1]["lv"] == 62 and rows[1]["traits"] == ["善"]
    assert ops.compute_candidates(env.cfg, db, sort="cost", limit=1)[0]["svt_id"] == 3
    assert len(ops.compute_candidates(env.cfg, db, max_cost=7)) == 1
    db.active_levels.clear()
    assert [
        r["svt_id"] for r in ops.compute_candidates(env.cfg, db, include_whitelist=True)
    ] == [1, 7, 8, 2800100]


def test_incident_preserves_state(env):
    ops.record_incident(
        env.cfg, "swap", "changed", "name", "弓柱子", "archer", "trial", 1, 22
    )
    state = ops.patrol_state(env.cfg)
    assert (
        state["keep"] and state["active_pillar"] == "弓柱子" and state["bbc_pid"] == 22
    )
    assert state["incidents_handled"][-1]["servant"] == "name"
    assert state["last_remaining_count"] == 1 and state["active_preset"] == "archer"


@pytest.mark.parametrize(
    "event,notice,major",
    [
        ("bbc_notice", "页面0任务结束！\n从者羁绊满级大于等于10级", False),
        ("bbc_notice", "AP不足", False),
        ("bbc_stopped_silently", "", False),
        ("bbc_dialog", "助战超时", True),
        ("bbc_notice", "需处于助战选择", False),
        ("bbc_notice", "找不到助战", True),
        ("bbc_notice", "未找到助战", True),
        ("bbc_notice", "助战刷新失败", True),
        ("bbc_notice", "黑杯Passionlip刷新次数耗尽", True),
        ("bbc_notice", "活动已结束", True),
        ("bbc_missing", "", True),
        ("bbc_ipc_timeout", "", True),
        ("stall_detected", "", True),
        ("auto_sell_failed", "", True),
        ("other", "", True),
        ("low_count", "", False),
    ],
)
def test_routing(event, notice, major):
    c = sup.classify_incident(
        dict(event=event, notices=[notice]), {"backup_pillar": "弓柱子"}
    )
    assert c.is_major == major and c.initial_effort == ("medium" if major else "low")
    assert sup.classify_incident(
        dict(event="bbc_dialog"), dict(low_bond_remaining=0)
    ).is_major


def healthy(**kwargs):
    return dict(
        dict(
            connected=True,
            pid=22,
            count="999",
            banner_rem=1,
            banner_stopped=None,
            dialogs=[],
            notices=[],
        ),
        **kwargs
    )


def harness(env, event="bbc_notice", responses=(), probes=None):
    elapsed = 0

    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds

    outcomes = iter(responses)

    def worker(cmd, **kwargs):
        response = next(outcomes)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, str):
            Path(cmd[cmd.index("-SummaryFile") + 1]).write_text(
                "report\nVERDICT: " + response, encoding="utf8"
            )
            response = 0
        return subprocess.CompletedProcess(cmd, response, "", "worker error")

    svc = CodexSupervisor(
        env.c,
        cfg=env.cfg,
        bbc_ctl=env.ctl,
        sentinel_fn=Mock(return_value=dict(event=event, notices=["sample"])),
        status_fn=Mock(side_effect=probes, return_value=healthy()),
        capture_fn=Mock(return_value={"game": None, "bbc": None}),
        resume_fn=Mock(return_value={"ok": True}),
        candidates_fn=Mock(return_value=[{"name": "候选"}]),
        runner=Mock(side_effect=worker),
        sleep_fn=Mock(side_effect=sleep),
        clock=lambda: elapsed,
    )
    return svc


@pytest.mark.parametrize(
    "event", ["stop_requested", "low_count", "bbc_ipc_timeout", "mumu_disconnected"]
)
def test_zero_token(env, event):
    svc = harness(env, event)
    assert svc.run().exit_code == 0
    svc.runner.assert_not_called()
    svc.capture.assert_not_called()
    assert ops.patrol_state(env.cfg)["supervisor_pid"] == os.getpid()
    if event == "low_count":
        env.ctl.set_battle_count.assert_called_once_with(999)
        svc.sleep.assert_called_once_with(2.0)
    elif event != "stop_requested":
        svc.sleep.assert_called_once_with(5.0)
    assert not env.c.escalation_path.exists()


def test_stop_before_start(env):
    svc = harness(env)
    env.stop.touch()
    assert svc.run().reason == "stop_requested"
    svc.watch.assert_not_called()


def test_watch_file_and_loop(env):
    svc = harness(env, responses=["RESUMED"])
    env.c.once = False
    config.atomic_json(env.cfg.runtime / "sentinel_alert.json", {"event": "bbc_notice"})
    svc.watch.side_effect = [10, {"event": "stop_requested"}]
    assert svc.run().reason == "stop_requested"
    assert svc.watch.call_count == 2 and svc.runner.call_count == 1
    assert svc.watch.call_args.kwargs["auto_sell_resume"]
    assert ops.patrol_state(env.cfg)["takeover_note"] == "fixture"


@pytest.mark.parametrize(
    "event,effort", [("low_count", "low"), ("mumu_disconnected", "medium")]
)
def test_fast_path_fallback(env, event, effort):
    svc = harness(env, event, ["RESUMED"], [healthy(notices=["blocked"]), healthy()])
    assert svc.run().exit_code == 0
    assert svc.attempts[0]["effort"] == effort
    env.ctl.set_battle_count.assert_not_called()


@pytest.mark.parametrize(
    "first", [1, 124, subprocess.TimeoutExpired("fake", 1), "RESUMED", 0]
)
def test_retry_and_spec(env, first):
    probes = (
        [healthy(connected=False), healthy()]
        if first in ("RESUMED", 0)
        else [healthy()]
    )
    svc = harness(env, responses=[first, "RESUMED"], probes=probes)
    assert svc.run().reason == "once"
    assert svc.capture.call_count == svc.candidates.call_count == 2
    assert [a["effort"] for a in svc.attempts] == ["low", "medium"]
    cmd = svc.runner.call_args.args[0]
    assert "-AutoReset" in cmd and "-File" in cmd and "-Image" not in cmd
    assert "high" in cmd and "danger-full-access" in cmd and "gpt-6.3-astra" in cmd
    spec = Path(cmd[cmd.index("-SpecFile") + 1]).read_text(encoding="utf8")
    expected_origin = config.original_bbc_dir(env.cfg).as_posix()
    for token in [
        "候选",
        "202000",
        "圣晶石",
        "TRIAL_STARTED",
        expected_origin,
        "sample",
        "Previous failure",
        '"attempt": 1',
        "ignore_bond(6, True)",
        "Verified 1280x720 Single-Slot Swap Playbook",
        "tap 1170 665",
        "raid_ops sync-profile --blueprint runtime/v2/blueprints/<active-blueprint>.json",
        "raid_ops confirm-bbc-dialog --only-party-mismatch",
        "Never nest MuMuIpcClient inside raid_ops.capture",
        "换户口必须同步换礼装",
        "后排礼装加成显示规则",
        "切队务必核对助战位位置",
        "弓柱子前排强化解除",
        "CODEX_SUPERVISOR_PLAYBOOK",
    ]:
        assert token in spec
    snapshot = json.loads(spec.split("## Patrol state\n")[1].split("\n##")[0])
    assert snapshot["incidents_handled"] == [3, 4, 5, 6, 7]


def test_custom_playbook_and_model_env(env, monkeypatch):
    playbook = env.c.work_dir / "custom_playbook.md"
    playbook.write_text("- Custom pillar priority: Lancer -> Archer\n", encoding="utf-8")
    monkeypatch.setenv("CODEX_SUPERVISOR_PLAYBOOK", str(playbook))
    monkeypatch.setenv("CODEX_SUPERVISOR_MODEL", "custom-codex-model")
    cfg_from_env = SupervisorConfig()
    assert cfg_from_env.playbook_path == playbook
    assert cfg_from_env.codex_model == "custom-codex-model"

    env.c.playbook_path = playbook
    env.cfg.bbc_settings_dir = "D:/custom-bbc/settings"
    svc = harness(env, responses=["RESUMED"])
    assert svc.run().reason == "once"
    cmd = svc.runner.call_args.args[0]
    spec = Path(cmd[cmd.index("-SpecFile") + 1]).read_text(encoding="utf-8")
    assert "## Local Raid Playbook (custom_playbook.md)" in spec
    assert "Custom pillar priority: Lancer -> Archer" in spec
    assert "D:/custom-bbc" in spec


@pytest.mark.parametrize(
    "responses,reason,code",
    [
        ([42], "codex_quota_exhausted", 42),
        (["ESCALATE redline"], "codex_escalated", 20),
        (["ALL_PILLARS_CLEARED"], "all_pillars_cleared", 0),
        ([1, 124], "max_attempts_failed", 20),
    ],
)
def test_terminal(env, responses, reason, code):
    svc = harness(env, responses=responses)
    result = svc.run()
    assert (result.reason, result.exit_code) == (reason, code)
    assert svc.runner.call_count == len(responses)
    assert config.read_json(env.c.escalation_path) == result.payload
    state = ops.patrol_state(env.cfg)
    assert not state["sentinel_active"] and state["keep"]
    assert state["supervisor_escalation"] == result.payload
    svc.status_fn.assert_not_called()


@pytest.mark.parametrize(
    "bad",
    [
        dict(dialogs=[1]),
        dict(banner_stopped="stopped"),
        dict(connected=1),
        dict(notices=["bad"]),
        dict(banner_readable=False),
    ],
)
def test_unknown_requires_independent_check(env, bad):
    svc = harness(env, responses=[0, 0], probes=[healthy(**bad), healthy(**bad)])
    assert svc.run().exit_code == 20
    assert svc.status_fn.call_count == 2


@pytest.mark.parametrize(
    "done",
    [
        healthy(banner_rem=0),
        healthy(notices=[(33, "页面0任务结束！\n已完成设定次数")], dialogs=[33]),
        healthy(banner_rem=None, banner_stopped="脚本已停止", count="0"),
    ],
)
def test_trial_promotes(env, done):
    svc = harness(
        env,
        "stall_detected",
        ["TRIAL_STARTED"],
        [healthy(), healthy(), done, done, healthy()],
    )
    assert svc.run().reason == "once"
    assert svc.resume.call_args.kwargs["count"] == 999
    assert svc.resume.call_args.kwargs["dismiss_dialogs"] == bool(done["notices"])
    assert ops.patrol_state(env.cfg)["last_remaining_count"] == 999


@pytest.mark.parametrize(
    "bad",
    [
        healthy(notices=["任务结束！从者羁绊满级"]),
        healthy(notices=["任务结束：全灭"]),
        healthy(notices=["次数超时"]),
        healthy(pid=23),
        healthy(notices=[(1, "完成")], dialogs=[1, 2]),
        healthy(banner_stopped="脚本已停止"),
    ],
)
def test_trial_cannot_be_bypassed(env, bad):
    svc = harness(env, responses=["TRIAL_STARTED", "RESUMED"], probes=[healthy(), bad])
    assert svc.run().reason == "trial_failed"
    assert svc.attempts[1]["effort"] == "medium"
    svc.resume.assert_not_called()


def test_trial_timeout(env):
    env.c.trial_timeout_sec = 20
    svc = harness(env, responses=["TRIAL_STARTED"] * 2)
    assert svc.run().reason == "trial_failed"
    assert all(a["failure"] == "trial timeout" for a in svc.attempts)
    svc.resume.assert_not_called()


def test_wrong_trial_count(env):
    svc = harness(
        env, responses=["TRIAL_STARTED"] * 2, probes=[healthy(banner_rem=999)] * 2
    )
    assert svc.run().reason == "trial_failed"
    svc.resume.assert_not_called()


def test_retry_trial_then_watch_archer(env):
    done = healthy(banner_rem=0)
    svc = harness(
        env,
        responses=["TRIAL_STARTED"] * 2,
        probes=[
            healthy(),
            healthy(notices=["任务结束！\n未知弹窗"]),
            healthy(),
            done,
            done,
            healthy(),
        ],
    )
    env.c.once = False
    svc.watch.side_effect = [dict(event="bbc_notice"), dict(event="stop_requested")]

    def change_pillar(*args, **kwargs):
        ops.update_state(env.cfg, active_pillar="弓柱子")
        return {"ok": True}

    svc.resume.side_effect = change_pillar
    assert svc.run().reason == "stop_requested"
    assert svc.watch.call_args.kwargs["pillar"] == "弓柱子"
    assert svc.runner.call_count == 2
    svc.resume.assert_called_once()


def test_custom_runtime_fatal_preserves_context(env):
    c = SupervisorConfig(config_path=env.c.config_path)
    svc = CodexSupervisor(
        c, cfg=env.cfg, sentinel_fn=Mock(side_effect=RuntimeError("sentinel failed"))
    )
    assert svc.config.escalation_path == env.c.escalation_path
    assert svc.config.incident_dir == env.c.incident_dir
    assert svc.run().exit_code == 20
    assert config.read_json(env.c.escalation_path)["message"] == "sentinel failed"


def test_routine_swap_updates_preset_and_resumes_without_trial(env):
    ops.update_state(env.cfg, active_preset="秩序女长跑队(虞美人+斯露德+玛修)")
    svc = harness(env, responses=["RESUMED"])
    worker = svc.runner.side_effect
    preset = "秩序女长跑队(虞美人+奥特琳德+玛修)"

    def change_preset(*args, **kwargs):
        ops.record_incident(env.cfg, "max_bond_swap", "单槽换人", active_preset=preset)
        return worker(*args, **kwargs)

    svc.runner.side_effect = change_preset
    assert svc.run().reason == "once"
    assert ops.patrol_state(env.cfg)["active_preset"] == preset
    svc.runner.assert_called_once()
    svc.status_fn.assert_called_once()
    svc.resume.assert_not_called()


def test_pillar_change_rejects_resumed_without_trial(env):
    assert ops.patrol_state(env.cfg)["active_pillar"] == "狂柱子"
    svc = harness(env, responses=["RESUMED", "RESUMED"])
    worker = svc.runner.side_effect

    def change_pillar(*args, **kwargs):
        ops.update_state(env.cfg, active_pillar="弓柱子")
        return worker(*args, **kwargs)

    svc.runner.side_effect = change_pillar
    assert svc.run().reason == "trial_failed"
    assert len(svc.attempts) == 2
    assert all("TRIAL_STARTED" in a["failure"] for a in svc.attempts)
    svc.resume.assert_not_called()


@pytest.mark.parametrize("cli", [ops, sup])
def test_cli_utf8_on_gbk_pipes(env, monkeypatch, cli):
    out = io.TextIOWrapper(io.BytesIO(), encoding="gbk")
    err = io.TextIOWrapper(io.BytesIO(), encoding="gbk")
    monkeypatch.setattr("sys.stdout", out)
    monkeypatch.setattr("sys.stderr", err)
    message = "玛尔达·〔圣诞〕★🏹"
    if cli is ops:
        args = ["record-incident", "--event", "swap", "--action", message]
    else:
        args = ["--once"]
        fake = Mock()
        fake.return_value.run.return_value = sup.SupervisorResult(0, "once", {"action": message})
        monkeypatch.setattr(sup, "CodexSupervisor", fake)
    assert cli.main([*args, "--config", str(env.c.config_path)]) == 0
    out.flush()
    assert json.loads(out.buffer.getvalue().decode("utf-8"))["action"] == message
    for stream in (out, err):
        assert stream.encoding == "utf-8" and stream.errors == "replace"


def test_rejected_edit_falls_back(env):
    env.ctl.set_battle_count.side_effect = RuntimeError("panel closed")
    svc = harness(env, "low_count", ["RESUMED"])
    assert svc.run().reason == "once"
    svc.runner.assert_called_once()


def test_stop_after_dispatch(env):
    svc = harness(env)

    def stop(*args, **kwargs):
        env.stop.touch()
        return subprocess.CompletedProcess([], 0)

    svc.runner.side_effect = stop
    assert svc.run().reason == "stop_requested"
    svc.status_fn.assert_not_called()


def test_stop_during_trial(env):
    svc = harness(env, responses=["TRIAL_STARTED"])
    svc.sleep.side_effect = lambda seconds: env.stop.touch() if seconds == 15 else None
    assert svc.run().reason == "stop_requested"
    svc.resume.assert_not_called()
    assert svc.runner.call_count == 1


def test_worker_paths_and_images(env, monkeypatch):
    monkeypatch.setenv("CODEX_SUPERVISOR_RUN_SCRIPT", "override.ps1")
    assert SupervisorConfig().run_codex_script == Path("override.ps1")
    env.c.auto_reset = False
    runner = Mock(return_value=subprocess.CompletedProcess([], 42))
    a = env.c.work_dir / "game's.png"
    b = env.c.work_dir / "bbc.png"
    a.touch()
    for count in (1, 2):
        if count == 2:
            b.touch()
        sup.dispatch_codex_incident(
            env.c,
            env.c.work_dir / "spec",
            env.c.work_dir / "summary",
            "low",
            "bbc_notice",
            "123",
            dict(game=a, bbc=b),
            runner=runner,
        )
        command = runner.call_args.args[0]
        assert "-AutoReset" not in " ".join(command)
        if count == 1:
            assert command[-2:] == ["-Image", str(a)]
        else:
            assert "game''s.png" in command[-1] and "bbc.png" in command[-1]


def test_private_watch_binding(env):
    fn = sup.configured_watch(env.c, env.cfg)
    assert fn.__globals__["load_config"]() is env.cfg
    assert fn.__globals__["ALERT_PATH"] == env.cfg.runtime / "sentinel_alert.json"
    assert sentinel.STATE_PATH.parent != env.cfg.runtime


def test_cli_flags(env, monkeypatch, capsys):
    fake = Mock()
    fake.return_value.run.return_value = sup.SupervisorResult(
        42, "codex_quota_exhausted", {"exit_code": 42}
    )
    monkeypatch.setattr(sup, "CodexSupervisor", fake)
    assert (
        sup.main(
            [
                "--once",
                "--no-auto-reset",
                "--no-auto-sell-resume",
                "--max-attempts",
                "1",
                "--config",
                str(env.c.config_path),
                "--codex-timeout",
                "30",
                "--pillar",
                "弓柱子",
            ]
        )
        == 42
    )
    c = fake.call_args.args[0]
    assert c.once and not c.auto_reset and not c.auto_sell_resume
    assert (
        c.max_attempts_per_incident == 1
        and c.codex_timeout_sec == 30
        and c.pillar == "弓柱子"
    )
    assert json.loads(capsys.readouterr().out)["exit_code"] == 42
