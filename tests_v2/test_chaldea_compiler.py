"""Offline Chaldea catalog, policy, compilation and trial handoff tests."""

import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock, call, patch

from guardian_v2 import (
    BBCController,
    BoxDB,
    ChaldeaCatalog,
    GuardianV2Engine,
    RuntimeJournal,
    classify_bbc_slots,
    compile_comp_to_bbc,
    comp_from_bbc_script,
    default_config,
    enforce_bbc_redlines,
    extract_share_id,
    fetch_chaldea_share,
    is_stop_requested,
    load_chaldea_userdata_comps,
    load_comps_from_dir,
    load_config,
    make_tier3_provider,
    match_comp_to_box,
    parse_chaldea_comp_dict,
    patrol_check,
    rank_comps_for_pillar,
    write_compiled_comp,
)
from guardian_v2.config import ROOT, atomic_json, read_json
from guardian_v2.patrol import load_box


class CompilerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = default_config()
        self.cfg.runtime_dir = str(self.root / "v2")
        self.cfg.pillars = [
            dict(name="A", enabled_for_raid=True, script=str(ROOT / "测试1.json"))
        ]
        self.path = self.root / "config.json"
        atomic_json(self.path, dict(asdict(self.cfg), chaldea_dir=str(self.root)))
        self.assertEqual(load_config(self.path).chaldea_dir, str(self.root))
        self.info = self.root / "info.json"
        self.account = self.root / "account.json"
        ids = [1, 2, 3, 4, 5, 6, 7, 8, 202000, 2800100]
        atomic_json(
            self.info,
            {f"S{i}": dict(SN=i, star=1 if i in (5, 6, 7) else 5) for i in ids},
        )
        rows = [
            dict(
                id=str(100 + i),
                svtId=i,
                lv=90,
                treasureDeviceLv1=2,
                skillLv1="10",
                skillLv2=9,
                skillLv3=8,
            )
            for i in ids
            if i != 3
        ]
        rows.extend(
            [
                dict(id=201, svtId=1, lv=90, treasureDeviceLv1=2),
                dict(svtId=9400010, limitCount=4),
            ]
        )
        atomic_json(
            self.account,
            dict(
                userGame=[dict(costMax=110, actMax=145, lv=150)],
                userSvt=rows,
                userEquip=[dict(equipId=210, lv=5)],
                userSvtCollection=[
                    dict(svtId=i, friendshipRank=rank)
                    for i, rank in [(5, 1), (6, 2), (7, 3), (8, 11), (2800100, 10)]
                ],
                userSvtAppendPassiveSkillLv=[
                    dict(
                        userSvtId=101,
                        appendPassiveSkillNums=[99, 100, 101, 104, 105],
                        appendPassiveSkillLvs=[9, 3, 10, 1, 4],
                    ),
                    dict(
                        userSvtId="201",
                        appendPassiveSkillNums=[101, 104],
                        appendPassiveSkillLvs=[3, 9],
                    ),
                ],
            ),
        )
        self.db = BoxDB.from_files(
            self.account, self.info, overlay_path=self.root / "overlay.json"
        )
        game = self.root / "userdata/game"
        atomic_json(game / "servants.1.json", [dict(collectionNo=123, id=1, name="S1")])
        atomic_json(
            game / "craftEssences.1.json",
            [dict(collectionNo=9, id=9400010, name="CE", cost=12)],
        )
        atomic_json(game / "mysticCodes.json", [dict(id=210, name="决战服")])
        self.catalog = ChaldeaCatalog(self.root, self.db)
        self.team = dict(
            id="first",
            name="Alpha",
            mysticCode="决战服",
            svts=[
                dict(
                    collectionNo=123,
                    skillLvs=[10, 9, 8],
                    appendSkillLvs=[0, 10],
                    ce=dict(collectionNo=9, mlb=True),
                ),
                dict(name="S2"),
                dict(svtId=3, support=True, ceName="Support", ceMlb=True),
                dict(svtId=7),
            ],
            actions=[
                dict(type="skill", skill=2, target=1),
                dict(type="orderChange", front=1, back=4),
                dict(type="masterSkill", skill=1),
                dict(type="np", slot=2),
            ],
        )
        self.comp = parse_chaldea_comp_dict(self.team, self.db, self.catalog)
        self.driver, self.bbc = Mock(), Mock()
        self.driver.process_ctl = None
        self.driver.stop_requested.return_value = False
        self.driver.screen_state.return_value = "battle"
        self.bbc.read_and_dismiss_notice.return_value = None
        self.now = 0

    def match(self, **changes):
        m = replace(self.comp.members[0], **changes)
        return match_comp_to_box(
            replace(self.comp, members=[m, *self.comp.members[1:]]), self.db, self.cfg
        )

    def test_copies_and_real_data(self):
        self.assertEqual(self.db.servants[1].skill_lvs, (10, 9, 8))
        self.assertEqual(self.db.servants[1].append_lvs, {1: 3, 2: 10, 5: 9})
        if not (ROOT / self.cfg.account_dump_path).is_file():
            self.skipTest("no local account dump")
        db = load_box(self.cfg)
        self.assertTrue(
            any(
                r.append_lvs.get(2) == 10 and max(r.skill_lvs) == 10
                for r in db.servants.values()
            )
        )
        for path in [ROOT / "测试1.json"]:
            if path.is_file():
                comp = comp_from_bbc_script(path, db)
                self.assertEqual(comp.master_equip_id, 17)
                self.assertEqual(
                    comp.waves[0].skills, read_json(path)["round1_turn0_skill"]
                )
                self.assertEqual(comp.source, "bbc_library")

    def test_import(self):
        self.assertEqual(self.comp.waves[0].skills, [[2, 1], [12, 1, 4], 10])
        self.assertEqual(self.comp.waves[0].nps, [2])
        self.assertEqual(self.comp.members[0].ce_id, 9400010)
        self.assertEqual(self.comp.members[0].min_appends, {2: 10})
        path = self.root / "userdata/user/userdata.json"
        atomic_json(
            path,
            dict(
                curUserKey=9,
                users=[
                    {},
                    dict(
                        id=9,
                        battleSim=dict(
                            teams=[self.team],
                            favoriteTeams=[dict(team=dict(self.team, id="fav")), 123],
                        ),
                    ),
                ],
            ),
        )
        comps = load_chaldea_userdata_comps(path, self.db, self.catalog)
        self.assertEqual([c.comp_id for c in comps], ["first", "fav"])
        self.assertEqual(comps[0].source, "chaldea_userdata")
        folder = self.root / "cache"
        atomic_json(folder / "entry.json", asdict(self.comp))
        self.assertEqual(load_comps_from_dir(folder, self.db), [self.comp])
        self.assertEqual(load_comps_from_dir(folder / "missing", self.db), [])

    def test_storage_cannot_supply_active_levels(self):
        data = read_json(self.account)
        data["userSvtStorage"] = [dict(svtId=1, lv=120, treasureDeviceLv1=5)]
        atomic_json(self.account, data)
        self.db = BoxDB.from_files(self.account, self.info, overlay_path=self.root / "overlay.json")
        self.assertEqual(self.db.servants[1].lv, 120)
        self.assertTrue(self.match().feasible)
        self.assertFalse(self.match(min_lv=100).feasible)

    def test_unsafe_actions_and_unresolved_swaps(self):
        data = read_json(ROOT / "测试1.json")
        data["round1_turn0_condition"] = ["unsupported"]
        script = self.root / "conditional.json"
        atomic_json(script, data)
        comp = comp_from_bbc_script(script, self.db)
        self.assertIn("unsupported_condition:1:0", comp.import_errors)
        self.comp.waves[0].skills = [[12, 1, 6]]
        with self.assertRaisesRegex(ValueError, "invalid_action"):
            compile_comp_to_bbc(self.comp, self.db, self.cfg)

    def test_share(self):
        for prefix in (
            "",
            "https://chaldea.center/laplace/share?id=",
            "https://link.chaldea.center/laplace/share?id=",
        ):
            self.assertEqual(extract_share_id(prefix + "102845"), "102845")
        self.assertIsNone(extract_share_id("https://example.org/laplace/share?id=1"))
        fetch = Mock(return_value=json.dumps(self.team))
        self.assertEqual(fetch_chaldea_share("102845", fetcher=fetch), self.team)
        fetch.assert_called_once_with("102845")
        fetch.return_value = "<html>"
        self.assertIsNone(fetch_chaldea_share("1", fetcher=fetch))
        fetch.side_effect = TimeoutError()
        self.assertIsNone(fetch_chaldea_share("1", fetcher=fetch))

    def test_rejections(self):
        for reason, requirements in [
            ("unknown_servant", dict(svt_id=99, name=None)),
            ("not_owned", dict(svt_id=3, name=None)),
            ("insufficient_lv", dict(min_lv=100)),
            ("insufficient_np", dict(min_np=3)),
            ("insufficient_skill", dict(min_skills=(10, 10, 10))),
            ("insufficient_append_2", dict(min_appends={2: 11})),
            ("missing_ce", dict(ce_id=9400999)),
            ("cost_overflow", dict(ce_cost=100)),
        ]:
            with self.subTest(reason=reason):
                match = self.match(**requirements)
                self.assertFalse(match.feasible)
                self.assertIn(reason, ",".join(match.reasons))
        self.db.servants[1].in_storage = True
        self.assertFalse(self.match().feasible)
        self.db.servants[1].in_storage = False
        self.db.craft_essences[9400010].max_limit_count = 3
        self.assertIn("missing_mlb", str(self.match().reasons))
        self.db.equips.clear()
        self.assertIn("missing_mystic_code", str(self.match().reasons))

    def test_bond_cost_and_tags(self):
        m = self.match()
        self.assertTrue(m.feasible, m.reasons)
        self.assertEqual(m.core_cost, 47)
        self.assertEqual([s.svt_id for _, s in m.backline_fill], [4, 5])
        self.db.cost_max = 53
        self.assertEqual([s.svt_id for _, s in self.match().backline_fill], [5, 6])
        self.db.servants[1].bond_rank = 10
        self.assertIn("max_bond_no_dreamfire:S1", self.match().reasons)
        self.assertTrue(self.match(svt_id=2800100, name=None, min_appends={}).feasible)
        self.db.servants[1].bond_rank = 0
        tagged = replace(self.comp, comp_id="tag", pillar_tags=["a"])
        rank = rank_comps_for_pillar("A", [self.comp, tagged], self.db, self.cfg)
        self.assertEqual(rank[0].score - rank[1].score, 50)
        self.assertFalse(rank_comps_for_pillar("B", [tagged], self.db, self.cfg))

    def test_compile_controller(self):
        raw = compile_comp_to_bbc(self.comp, self.db, self.cfg)
        self.assertEqual(raw, enforce_bbc_redlines(raw, self.cfg, battle_mode="trial"))
        self.assertEqual(
            [raw[f"servant_{i}_name"] for i in range(6)],
            ["S1", "S2", "S3", "S7", None, None],
        )
        self.assertEqual(
            [
                raw[k]
                for k in ("clearAP", "allowOtherApple", "assistIdx", "master_equip")
            ],
            [0, 0, 2, 17],
        )
        self.assertEqual(raw["round1_turn0_skill"], [[2, 1], [12, 1, 4], 10])
        self.assertEqual(raw["round1_turn0_np"], [2])
        self.assertFalse(any("sq" in k.lower() or "quartz" in k.lower() for k in raw))
        self.assertEqual(
            list(classify_bbc_slots(raw).values()),
            ["core", "core", "support", "core", "backline", "backline"],
        )
        bp, path = write_compiled_comp(self.match(), self.db, self.cfg, pillar_name="A")
        self.assertEqual(bp.slots[4].svt_id, 4)
        self.assertEqual(read_json(path), raw)
        win = Mock()
        ctl = BBCController(
            self.cfg, windows=win, runtime=self.root / "runtime", validate_lab=Mock()
        )
        win.identity.return_value = (1, 2, ctl.lab / "dist/BBchannel64/BBchannel.exe")
        win.dialogs.side_effect = [[], [3], [3], [], []]
        ctl.load_profile(path)
        win.set_path.assert_called_once_with(3, path.resolve())

    def engine(self):
        comps = [self.comp, replace(self.comp, comp_id="second", title="Beta")]
        provider = make_tier3_provider(lambda pillar: comps, self.db, self.cfg)
        return GuardianV2Engine(
            self.cfg,
            self.db,
            self.bbc,
            Mock(),
            self.driver,
            tier3_provider=provider,
            clock=lambda: self.now,
        )

    def test_legacy_stop(self):
        engine = self.engine()
        with patch("guardian_v2.config.ROOT", self.root):
            stop = self.root / "runtime/stop"
            stop.parent.mkdir()
            stop.touch()
            self.assertTrue(is_stop_requested(self.cfg))
            self.assertEqual(engine.step_once(), "stopped")
            self.assertFalse(engine.clearer.clear_all_exp("A").cleared_all)
            self.assertFalse(engine.healer.handle_network_error())
            with self.assertRaisesRegex(RuntimeError, "stopped"):
                engine.editor.apply_blueprint(
                    "A", engine.state.blueprint, engine.source
                )
            RuntimeJournal(self.cfg.runtime).write_status("running")
            self.assertEqual(patrol_check(self.path)["reason"], "paused")
            self.driver.retry_network.assert_not_called()
            self.driver.enter_sell_screen.assert_not_called()

    def start_trials(self):
        engine = self.engine()
        self.driver.screen_state.return_value = dict(
            state="support_search", searching_since=-999
        )
        self.assertEqual(engine.step_once(), "tier3_trial_started")
        self.assertEqual(engine.state.blueprint.name, "Alpha")
        self.assertEqual(
            read_json(self.bbc.load_profile.call_args.args[0])["clearAP"], 0
        )
        self.driver.screen_state.return_value = "battle"
        self.now += self.cfg.timeouts.trial_battle_max_sec
        self.assertEqual(engine.step_once(), "tier3_trial_started")
        self.driver.withdraw_battle.assert_called_once()
        self.assertEqual(engine.state.blueprint.name, "Beta")
        self.assertEqual(
            read_json(self.bbc.load_profile.call_args.args[0])["clearAP"], 0
        )
        self.assertEqual(self.bbc.set_battle_count.call_args_list, [call(1), call(1)])
        return engine

    def test_promote(self):
        engine = self.start_trials()
        self.bbc.read_and_dismiss_notice.return_value = "次数已达"
        self.driver.battle_succeeded.return_value = True
        self.assertEqual(engine.step_once(), "trial_promoted_continuous")
        self.bbc.set_battle_count.assert_called_with(0)
        profile = read_json(self.bbc.load_profile.call_args.args[0])
        self.assertEqual((profile["clearAP"], profile["allowOtherApple"]), (1, 1))
        self.assertFalse(engine.state.in_trial_mode)
        self.assertIsNone(engine.trial_since)

    def test_exhaustion(self):
        engine = self.start_trials()
        self.now *= 2
        self.assertEqual(engine.step_once(), "paused_no_comp")
        self.assertEqual(self.driver.withdraw_battle.call_count, 2)
        self.assertEqual(engine.journal.read_status()["state"], "paused")
        self.assertIsNone(engine.provider("A"))
        self.assertEqual(engine.provider("B")[0].name, "Alpha")

    def test_cli(self):
        if not (ROOT / self.cfg.account_dump_path).is_file():
            self.skipTest("no local account dump")
        result = subprocess.run(
            [sys.executable, "v2.py", "match-comps", "--source", "测试1.json"],
            cwd=ROOT,
            capture_output=True,
            encoding="utf8",
            timeout=60,
            check=True,
        )
        self.assertEqual(json.loads(result.stdout)["feasible"][0]["title"], "测试1")
