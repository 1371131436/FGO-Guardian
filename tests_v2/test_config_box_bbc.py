"""No live BBC, MuMu, ADB or desktop input."""

import json
import shutil
import tempfile
import tkinter
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import Mock, patch

from guardian_v2.bbc_ctl import BBCController, _Windows, sync_settings_to_lab
from guardian_v2.box_db import (
    BondOverlay,
    BoxDB,
    can_use_dreamfire,
    classify_bbc_slots,
    pick_backline_candidates,
)
from guardian_v2.config import (
    ROOT,
    atomic_json,
    default_config,
    enforce_bbc_redlines,
    load_config,
    read_json,
    write_sanitized_profile,
)

IDS = {
    "玛修": 800100,
    "奥伯龙": 2800100,
    "杀狐": 604200,
    "希耶尔": 2300900,
    "所长": 4000100,
    "C呆": 504500,
    "批阶公主": 2800900,
    "弓凛": 202000,
    "汇呆": 704700,
    "糖果藤蔓": 1001800,
    "果子龙": 2801100,
}


class Offline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = load_config()
        self.cfg.runtime_dir = str(self.root / "runtime/v2")
        self.cfg.bbc_settings_dir = str(self.root / "source/settings")


class ConfigTests(Offline):
    def test_defaults(self):
        cfg = load_config()
        self.assertEqual(cfg, default_config())
        if (ROOT / "raid_v2.json").is_file():
            self.assertEqual(asdict(cfg), read_json(ROOT / "raid_v2.json"))
        self.assertFalse(cfg.pillars[0]["enabled_for_raid"])
        self.assertEqual(
            [e.svt_id for e in cfg.bond_policy.dreamfire_whitelist], list(IDS.values())[:7]
        )
        self.assertEqual(
            [e.svt_id for e in cfg.bond_policy.backline_exclude], list(IDS.values())[7:]
        )

    def test_rejected_redlines(self):
        path = self.root / "cfg.json"
        for key, value in [
            ("allow_saint_quartz_ap", True),
            ("allow_saint_quartz_continue", True),
            ("allow_exp_feeding", True),
            ("sell_only_exp_unlocked", False),
            ("sell_only_exp_unlocked", 1),
            ("apple_policy", "stone"),
        ]:
            with self.subTest(key=key):
                data = asdict(self.cfg)
                data["redlines"][key] = value
                atomic_json(path, data)
                with self.assertRaises(ValueError):
                    load_config(path)

    def test_sanitize(self):
        raw = dict(
            useStone=True,
            allowStone=1,
            stoneApple=1,
            saintQuartz=True,
            ignoreFriendship="all",
            nested=[{"use_SQ": True}],
        )
        src = self.root / "脚本.json"
        atomic_json(src, raw)
        before = src.read_bytes()
        result = enforce_bbc_redlines(raw, self.cfg)
        self.assertEqual(raw, read_json(src))
        self.assertEqual(result, read_json(write_sanitized_profile(src, self.cfg)))
        self.assertEqual(src.read_bytes(), before)
        for key in ("useStone", "allowStone", "stoneApple", "saintQuartz"):
            self.assertEqual(result[key], 0)
        self.assertEqual(result["nested"][0]["use_SQ"], 0)
        self.assertEqual(result["connectMode"], "MuMuApi")
        self.assertEqual(result["ignoreFriendship"], "")
        for key in ("clearAP", "allowOtherApple", "fullFriendshipStop"):
            self.assertEqual(result[key], 1)
        trial = enforce_bbc_redlines(raw, self.cfg, battle_mode="trial")
        self.assertEqual((trial["clearAP"], trial["allowOtherApple"]), (0, 0))
        with self.assertRaises(ValueError):
            write_sanitized_profile(src, self.cfg, "../bad.json")
        with self.assertRaises(ValueError):
            write_sanitized_profile(self.cfg.runtime / "profiles" / src.name, self.cfg)

    def test_quartz_selection(self):
        for selection in ["saint_quartz", "Stone", "圣晶石", {"type": "SQ"}]:
            with self.assertRaises(ValueError):
                enforce_bbc_redlines({"appleList": ["gold", selection]}, self.cfg)


class BoxTests(Offline):
    def setUp(self):
        super().setUp()
        entries = self.cfg.bond_policy.dreamfire_whitelist + self.cfg.bond_policy.backline_exclude
        meta = {e.name: dict(SN=str(e.svt_id), star=5) for e in entries}
        for i in range(1, 8):
            meta[str(i) + "号"] = dict(
                SN=i, star=i - 1 if i < 7 else 5, other_name=["Foo " + str(i)]
            )
        active = [dict(svtId=row["SN"], lv="1") for row in meta.values() if row["SN"] != 7]
        active += [
            dict(svtId=1, lv=3, treasureDeviceLv1=2),
            dict(svtId=9000010, lv=1),
            dict(svtId=9300010, lv=30, limitCount=2),
            dict(svtId=8999999, lv=1),
        ]
        bonds = [
            dict(svtId=i, friendshipRank=str(rank), friendshipExceedCount=extra, friendship=points)
            for i, rank, extra, points in [
                (1, 1, 0, 50),
                (2, 11, 2, 0),
                (3, 10, 0, 2),
                (4, 1, 0, 10),
                (5, 1, 0, 10),
                (6, 0, 0, 0),
                (800100, 10, 1, 0),
            ]
        ]
        account = dict(
            userGame=[dict(costMax="114", actMax="140", lv="150")],
            userSvt=active,
            userSvtCollection=bonds,
            userSvtGrand=[dict(svtId="1")],
            userEquip=[dict(equipId="9", lv="5")],
            userSvtStorage=[
                dict(svtId=7, lv=100),
                dict(svtId=1, lv=3, treasureDeviceLv1=5),
                dict(svtId=9300010, lv=10, limitCount=4),
            ],
        )
        paths = [self.root / f"{n}.json" for n in range(4)]
        for p, data in zip(paths, [account, meta, {"衣服": {"SN": "2"}}]):
            atomic_json(p, data)
        self.db = BoxDB.from_files(*paths)
        self.overlay = paths[-1]

    def candidates(self, cost=16, excluded=()):
        return [s.svt_id for s in pick_backline_candidates(self.db, self.cfg, excluded, cost, 1000)]

    def test_parse(self):
        db = self.db
        self.assertEqual((db.cost_max, db.act_max, db.master_lv), (114, 140, 150))
        self.assertEqual(db.master_info[2]["name"], "衣服")
        self.assertEqual(db.equips, {9: 5})
        self.assertEqual(db.resolve_servant_id("ＦＯＯ1"), 1)
        self.assertEqual(len(db.servants), 18)
        s = db.servants[1]
        self.assertEqual(
            (s.lv, s.np_lv, s.copy_count, s.in_storage, s.is_grand), (3, 5, 3, False, True)
        )
        self.assertTrue(db.servants[7].in_storage)
        ce = db.craft_essences[9300010]
        self.assertEqual((ce.max_lv, ce.count, ce.mlb), (30, 2, True))
        self.assertEqual([db.servants[i].cost for i in range(1, 7)], [4, 3, 4, 7, 12, 16])

    def check_policy(self):
        for alias, sid in IDS.items():
            self.assertEqual(self.db.resolve_servant_id(alias), sid)
        for e in self.cfg.bond_policy.dreamfire_whitelist + self.cfg.bond_policy.backline_exclude:
            self.assertEqual(self.db.resolve_servant_id(e.name), e.svt_id)
        self.assertEqual(self.db.servants[800100].cost, 0)
        self.assertEqual(can_use_dreamfire("玛修", self.db, self.cfg), (True, "whitelisted"))
        self.assertIn(800100, self.candidates())
        self.assertFalse(set(self.candidates()).intersection(list(IDS.values())[1:]))

    def test_policy_and_order(self):
        self.check_policy()
        self.assertFalse(can_use_dreamfire("杀狐", self.db, self.cfg)[0])
        self.assertFalse(can_use_dreamfire(2, self.db, self.cfg)[0])
        self.assertEqual(self.candidates(), [6, 5, 4, 1, 800100, 2])
        self.assertEqual(self.candidates(7, [4]), [1, 800100, 2])
        self.assertEqual(self.candidates(0), [800100])

    def test_overlay(self):
        self.db.overlay.mark_max_bond(1, 10)
        self.assertNotIn(1, self.candidates())
        self.db.overlay.record_dreamfire_used(1, 11)
        self.assertIn(1, self.candidates())
        self.assertEqual(BondOverlay(self.overlay).get(1), {"rank": 10, "cap": 11})
        self.db.overlay.mark_max_bond(800100, 15)
        self.assertFalse(can_use_dreamfire(800100, self.db, self.cfg)[0])
        self.assertNotIn(800100, self.candidates())

    def test_real_account(self):
        path = ROOT / self.cfg.account_dump_path
        if not path.exists():
            self.skipTest("no local account")
        self.db = BoxDB.from_files(
            path, self.cfg.servant_info_path, self.cfg.master_info_path, self.overlay
        )
        self.check_policy()

    def test_slots(self):
        expected = {0: "core", 1: "support", 2: "core", 3: "core", 4: "backline", 5: "backline"}
        self.assertEqual(classify_bbc_slots(read_json(ROOT / "测试1.json")), expected)
        self.assertEqual(
            classify_bbc_slots(
                dict(assistIdx=1, usedServant=[0, 1, 2], round9_turn12_skill=[2, [12, 1, 4]])
            ),
            expected,
        )
        pillar = Path(load_config().bbc_settings_dir) / "柱子战.json"
        if pillar.exists():
            expected.update({1: "core", 2: "support"})
            self.assertEqual(classify_bbc_slots(read_json(pillar)), expected)


class ControllerTests(Offline):
    def setUp(self):
        super().setUp()
        self.win = Mock()
        self.win.bbc.notices.return_value = []
        self.ctl = BBCController(
            self.cfg,
            windows=self.win,
            validate_lab=Mock(),
            runtime=self.root / "runtime",
            timeout=0.2,
        )
        self.ctl.runtime.mkdir()
        self.win.identity.return_value = (42, 99, self.ctl.lab / "dist/BBchannel64/BBchannel.exe")
        self.ops = []
        self.answers = {
            "v2:version": "V2",
            "v2:start": "started",
            "v2:confirm": "confirm",
            "v2:cancel": "cancel",
            "v2:set_count:0": "0",
            "v2:status": json.dumps({"has_confirm_dialog": True}),
        }

        def tick(_):
            req = self.ctl.runtime / "p3/99.request"
            op = req.read_text()
            req.unlink()
            self.ops.append(op)
            req.with_suffix(".reply").write_text("0\n" + self.answers[op], encoding="utf8")

        sleeper = patch("guardian_v2.bbc_ctl.time.sleep", side_effect=tick)
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def test_protocol(self):
        self.assertEqual(self.ctl.ask_tk("v2:version"), "V2")
        self.assertEqual(self.ctl.set_battle_count(0), "0")
        self.assertEqual(self.ctl.start_and_confirm(lambda s: s["has_confirm_dialog"]), "confirm")
        self.assertEqual(
            self.ops, ["v2:version", "v2:set_count:0", "v2:start", "v2:status", "v2:confirm"]
        )
        for n in (True, 1.2, -1, 10000):
            with self.assertRaises(ValueError):
                self.ctl.set_battle_count(n)
        self.win.identity.return_value = (42, 99, self.root / "BBchannel.exe")
        with self.assertRaises(RuntimeError):
            self.ctl.verify_lab()

    def test_stop_cancel(self):
        with self.assertRaises(RuntimeError):
            self.ctl.start_and_confirm(lambda s: False)
        self.assertEqual(self.ops[-1], "v2:cancel")
        self.ctl.stop.touch()
        for op in ("v2:start", "v2:confirm", "v2:set_count:0"):
            with self.assertRaisesRegex(RuntimeError, "stopped"):
                self.ctl.ask_tk(op)
        self.assertEqual(self.ctl.ask_tk("v2:cancel"), "cancel")
        self.assertEqual(self.ctl.status()["notices"], [])

    def test_stop_during_preview(self):
        def verify(state):
            self.ctl.stop.touch()
            return True

        with self.assertRaisesRegex(RuntimeError, "stopped"):
            self.ctl.start_and_confirm(verify)
        self.assertEqual(self.ops, ["v2:start", "v2:status", "v2:cancel"])

    def test_file_edit_and_readback(self):
        backend = object.__new__(_Windows)
        backend.w = Mock()
        backend.w.EnumChildWindows.side_effect = lambda h, add, arg: add(70, arg)
        backend.w.GetClassName.return_value = "Edit"
        backend.w.GetDlgCtrlID.return_value = 1148
        path = self.root / "配置.json"
        with patch("guardian_v2.bbc_ctl.ctypes.windll", create=True) as dll:
            with self.assertRaisesRegex(RuntimeError, "path mismatch"):
                backend.set_path(47, path)

            def read(h, msg, length, buf):
                self.assertEqual((h, msg), (70, 13))
                buf.value = str(path)

            dll.user32.SendMessageW.side_effect = read
            backend.set_path(47, path)
        backend.w.SendMessage.assert_called_with(70, 12, 0, str(path))
        backend.post(47, 1)
        backend.w.PostMessage.assert_called_once_with(47, 273, 1, 0)

    def test_notice(self):
        self.assertIsNone(self.ctl.read_and_dismiss_notice())
        self.win.bbc.notices.return_value = [(77, "羁绊满级")]
        self.win.dialogs.return_value = [77]
        self.assertEqual(self.ctl.read_and_dismiss_notice(), "羁绊满级")
        self.win.bbc.capture.return_value.save.assert_called_once()
        self.win.post.assert_called_once_with(77, 1)

    def test_profile(self):
        src = self.root / "任意.json"
        atomic_json(src, dict(assistIdx=2, usedServant=[0], NPlevel=1))
        with self.assertRaises(ValueError):
            self.ctl.load_profile(src)
        path = write_sanitized_profile(src, self.cfg)
        self.win.dialogs.side_effect = [[], [47], [47], [], []]
        self.ctl.load_profile(path)
        self.win.set_path.assert_called_once_with(47, path.resolve())
        self.assertEqual([c.args for c in self.win.post.call_args_list], [(42, 8), (47, 1)])
        atomic_json(path, dict(read_json(path), useStone=1))
        with self.assertRaises(ValueError):
            self.ctl.load_profile(path)

    def test_sync(self):
        src = Path(self.cfg.bbc_settings_dir)
        atomic_json(src / "a.json", {})
        atomic_json(src / "skip.txt", {})
        atomic_json(src.parent / "assets/sub/item", {})
        sync_settings_to_lab(src, self.ctl.lab)
        self.assertTrue((self.ctl.lab / "assets/sub/item").exists())
        self.assertFalse((self.ctl.lab / "settings/skip.txt").exists())
        self.assertEqual(read_json(self.ctl.lab / "settings/a.json"), {})
        with self.assertRaises(ValueError):
            sync_settings_to_lab(src, src.parent)


class TclTests(Offline):
    def test_dispatch(self):
        path = self.root / "guardian_tk.tcl"
        shutil.copyfile(ROOT / path.name, path)
        t = tkinter.Tcl()
        self.assertEqual(t.call("info", "complete", path.read_text(encoding="utf8")), 1)
        t.call("source", "-encoding", "utf-8", str(path))
        t.eval(r"""
            set open 0
            set count 5
            proc ::guardian::tree {w} {
                set rows {{.panel Label 0 0 1 1 刷本次数} {.start Label 0 0 1 1 MuMuApi已连接}
                          {.!assistreport Toplevel} {.!assistreport.ok Button 0 0 1 1 确认开始}
                          {.!assistreport.no Button 0 0 1 1 返回设置}}
                if {$::open} {lappend rows {.entry Entry 90 0}}
                return $rows
            }
            proc winfo {op w} {
                if {$op eq "toplevel"} {return [expr {$w eq {.!assistreport} ? $w : {.}}]}
                return 0
            }
            proc wm args {return "标题\n\"\\\t"}
            proc bind {w args} {return [expr {$w eq ".panel" ? "showDetaiSetting" : "startScript"}]}
            proc event args {set ::open 1}
            proc .entry {op args} {
                if {$op eq "insert"} {set ::count [lindex $args 1]}
                return $::count
            }
            proc .!assistreport.ok args {set ::action confirm}
            proc .!assistreport.no args {set ::action cancel}
        """)

        def ask(op):
            return str(t.call("::guardian::dispatch", op))

        self.assertEqual(ask("version"), "P41")
        self.assertIn("^p41:([a-f0-9]{32}):([1-9][0-9]{0,2})", path.read_text(encoding="utf8"))
        state = json.loads(ask("v2:status"))
        self.assertIsNone(state["count"])
        self.assertTrue(state["connected"] and state["has_confirm_dialog"])
        self.assertEqual(state["popups"], [dict(path=".!assistreport", title='标题\n"\\\t')])
        for n in ("0", "1", "9999"):
            self.assertEqual(ask("v2:set_count:" + n), n)
            self.assertEqual(json.loads(ask("v2:status"))["count"], n)
        for n in ("00", "-1", "10000", "1:confirm"):
            with self.assertRaises(tkinter.TclError):
                ask("v2:set_count:" + n)
        self.assertEqual(ask("v2:start"), "started")
        self.assertEqual(ask("v2:confirm"), "confirm")
        (self.root / "runtime/stop").touch()
        self.assertEqual(ask("v2:version"), "V2")
        self.assertTrue(json.loads(ask("v2:status"))["panel_open"])
        self.assertEqual(ask("v2:cancel"), "cancel")
        for op in ("v2:start", "v2:confirm", "v2:set_count:1"):
            with self.assertRaisesRegex(tkinter.TclError, "stopped"):
                ask(op)
