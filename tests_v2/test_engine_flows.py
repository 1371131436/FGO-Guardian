"""Offline orchestration simulations. All side effects use temporary storage and fakes."""

import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import Mock, call, patch

from guardian_v2 import (
    AllWorkspacesExhaustedError,
    BondOverlay,
    BoxDB,
    BudgetExceededError,
    FullBoxClearer,
    GuardianV2Engine,
    RuntimeJournal,
    SelfHealer,
    SellSafetyError,
    SellSummary,
    SingleSlotPartyEditor,
    WorkspacePool,
    blueprint_from_bbc_script,
    classify_notice,
    default_config,
    patrol_check,
)
from guardian_v2.box_db import ServantRecord
from guardian_v2.config import ROOT, atomic_json, read_json, _normalized


class Flows(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = default_config()
        self.cfg.runtime_dir = str(self.root / "v2")
        self.config_path = self.root / "raid.json"
        self.sample = ROOT / "测试1.json"
        self.cfg.pillars = [
            dict(
                name="A",
                enabled_for_raid=True,
                presets=[str(self.sample), str(self.sample)],
            )
        ]
        atomic_json(self.config_path, asdict(self.cfg))
        self.journal = RuntimeJournal(self.cfg.runtime)
        self.db = BoxDB(BondOverlay(self.cfg.runtime / "bond_overlay.json"))
        self.db.cost_max = 117
        policy = self.cfg.bond_policy
        for e in policy.dreamfire_whitelist + policy.backline_exclude:
            self.add(e.svt_id, e.name, 5, 0)
        for i, name in enumerate(
            [
                "刑部姬",
                "斯卡哈",
                "梵高〔矿工〕",
                "牛若丸",
                "后排甲",
                "后排乙",
                "低星",
                "高星",
            ],
            1,
        ):
            self.add(i, name, 1 if i == 7 else 5, 1 if i == 8 else 3)
        self.db.servants[800100].bond_rank = 6
        self.bbc, self.driver, self.brain = Mock(), Mock(), Mock()
        self.bbc.read_and_dismiss_notice.return_value = None
        self.driver.stop_requested.return_value = False
        self.driver.process_ctl = None
        self.driver.screen_state.return_value = "running"
        self.driver.screenshot.return_value = None
        self.driver.current_party_svt_ids.return_value = [1, 2, 3, 4, 5, 6]
        self.driver.ce_total_cost.return_value = 10
        self.driver.detect_max_bond_slots.return_value = []
        self.driver.find_any_alive_pillar.return_value = None
        self.driver.battle_succeeded.return_value = True
        self.driver.ensure_exp_unlocked_filter.return_value = True
        self.driver.verify_sell_confirm_safe.return_value = True
        self.driver.select_exp_batch.return_value = 99
        self.now = 0
        self.engine = self.build()
        self.bp = self.engine.state.blueprint
        self.editor = self.engine.editor
        self.clearer = self.engine.clearer

    def add(self, sid, name, star, rank):
        self.db.servant_info[sid] = {"name": name}
        self.db.names[_normalized(name)] = sid
        self.db.servants[sid] = ServantRecord(
            sid, name, star, self.db.overlay, bond_rank=rank, in_storage=False
        )

    def build(self, **kwargs):
        return GuardianV2Engine(
            self.cfg,
            self.db,
            self.bbc,
            self.brain,
            self.driver,
            clock=lambda: self.now,
            **kwargs
        )

    def tick(self, notice=None):
        self.bbc.read_and_dismiss_notice.return_value = notice
        return self.engine.step_once()

    def test_notices(self):
        for kind, strings in {
            "full_box": "满仓 持有数 灵基持有 从者已满 种火已满 仓库已满 已达上限",
            "max_bond": "从者羁绊满级 羁绊满级 羁绊已满 绊满",
            "pillar_defeated": "讨伐完成 已被击败 压制完成 活动已结束 柱子已击败 无法出击",
            "ap_empty": "苹果不足 体力不足 AP不足 无可用苹果",
            "count_done": "已完成设定次数 次数已达 次数用完",
            "user_stopped": "用户退出 手动停止",
            "unknown": "hello",
        }.items():
            for msg in strings.split():
                self.assertEqual(classify_notice(msg).kind, kind, msg)
        for text in ("从者羁绊满级：奥伯龙（12）", "奥伯龙羁绊已满 12级"):
            event = classify_notice(text)
            self.assertEqual(
                (event.servant_hint, event.bond_level, event.raw_text),
                ("奥伯龙", 12, text),
            )

    def test_batches(self):
        self.driver.has_eligible_exp_cards.side_effect = [True] * 3 + [False]
        self.assertEqual(
            self.clearer.clear_all_exp("A"), SellSummary(3, 297, True, True)
        )
        self.driver.ensure_exp_unlocked_filter.assert_called_once_with([1, 2, 3, 4, 5])
        self.driver.return_to_pillar.assert_called_once_with("A")
        lines = self.journal.events_path.read_text("utf8").splitlines()
        self.assertEqual([json.loads(line)["cards"] for line in lines], [99] * 3)

    def test_cancel(self):
        self.driver.has_eligible_exp_cards.return_value = True
        for value in (False, None, 1):
            self.driver.verify_sell_confirm_safe.return_value = value
            with self.assertRaises(SellSafetyError):
                self.clearer.clear_all_exp("A")
        self.assertEqual(self.driver.cancel_sell_confirm.call_count, 3)
        self.driver.confirm_sell_batch.assert_not_called()

    def test_sale_guards(self):
        self.driver.ensure_exp_unlocked_filter.return_value = False
        with self.assertRaises(SellSafetyError):
            self.clearer.clear_all_exp("A")
        self.driver.select_exp_batch.assert_not_called()
        self.cfg.redlines.allow_exp_feeding = True
        with self.assertRaises(RuntimeError):
            self.clearer.clear_all_exp("A")
        self.assertEqual(self.driver.enter_sell_screen.call_count, 1)

    def test_sale_bounds(self):
        self.driver.has_eligible_exp_cards.return_value = True
        self.assertEqual(
            self.clearer.clear_all_exp("A", max_batches=1),
            SellSummary(1, 99, False, True),
        )
        self.driver.stop_requested.return_value = True
        self.assertEqual(
            self.clearer.clear_all_exp("A"), SellSummary(0, 0, False, False)
        )

    def test_full_notice(self):
        self.driver.has_eligible_exp_cards.side_effect = [True, False]
        self.assertEqual(self.tick("从者已满"), "cleared_box_resumed")
        self.driver.return_to_pillar.assert_called_once_with("A")
        self.bbc.set_battle_count.assert_called_once_with(0)
        self.bbc.start_and_confirm.assert_called_once()

    def test_no_resume_partial_sale(self):
        self.driver.has_eligible_exp_cards.return_value = False
        self.driver.return_to_pillar.return_value = False
        self.assertEqual(self.tick("满仓"), "incomplete_sale")
        self.bbc.start_and_confirm.assert_not_called()

    def test_blueprint(self):
        self.assertEqual(
            [s.role for s in self.bp.slots],
            ["core", "support", "core", "core", "backline", "backline"],
        )
        self.assertEqual(self.bp.slots[1].cost, 0)
        self.assertEqual(self.bp.master_equip_id, 17)
        self.assertFalse(
            self.editor.plan_backline_swap(
                self.bp, [4, 0], list(range(1, 7))
            ).can_swap_in_place
        )

    def test_backline_cost_and_exclusions(self):
        ids = list(range(1, 7))
        self.db.cost_max = 84
        plan = self.editor.plan_backline_swap(self.bp, [4, 5], ids, 20)
        self.assertTrue(plan.can_swap_in_place)
        self.assertEqual([r.svt_id for _, _, r in plan.replacements], [8, 800100])
        self.assertEqual(plan.remaining_cost, 0)
        self.assertEqual(self.db.overlay.get(5), {"rank": 10})
        self.db.cost_max = 71
        plan = self.editor.plan_backline_swap(self.bp, [4, 5], ids, 20)
        self.assertEqual([r.svt_id for _, _, r in plan.replacements], [7, 800100])
        self.db.cost_max = 70
        self.assertFalse(
            self.editor.plan_backline_swap(self.bp, [4, 5], ids, 20).can_swap_in_place
        )

    def test_backline_resume(self):
        self.driver.detect_max_bond_slots.return_value = [4]
        self.assertEqual(self.tick("羁绊满级"), "backline_swapped_resumed")
        self.driver.replace_party_slot.assert_called_once_with(
            4, self.db.servants[8], keep_ce=True
        )
        self.bbc.load_profile.assert_not_called()
        self.bbc.start_and_confirm.assert_called_once()
        self.assertEqual(self.bp.slots[4].svt_id, 8)

    def test_dreamfire(self):
        self.driver.current_party_svt_ids.return_value[0] = 2800100
        self.assertEqual(self.tick("奥伯龙羁绊满级 10"), "dreamfire_resumed")
        self.driver.apply_dreamfire_or_continue.assert_called_once_with(2800100)
        self.assertEqual(self.db.overlay.get(2800100), {"rank": 10, "cap": 11})

    def test_no_backline_dreamfire_for_core_only(self):
        self.driver.current_party_svt_ids.return_value[4] = 2800100
        self.assertEqual(self.tick("奥伯龙羁绊满级"), "backline_swapped_resumed")
        self.driver.apply_dreamfire_or_continue.assert_not_called()

    def test_switch_trial_promote(self):
        provider = Mock(return_value=(self.bp, self.sample))
        self.engine = self.build(tier3_provider=provider)
        self.driver.detect_max_bond_slots.return_value = [0]
        self.assertEqual(self.tick("羁绊满级"), "blueprint_switched_resumed")
        self.driver.apply_party_blueprint.assert_called_once()
        self.assertEqual(self.tick("羁绊满级"), "tier3_trial_started")
        provider.assert_called_once_with("A", self.db, self.cfg)
        path = self.bbc.load_profile.call_args.args[0]
        self.assertEqual(read_json(path)["clearAP"], 0)
        self.assertEqual(self.tick("次数已达"), "trial_promoted_continuous")
        self.assertFalse(self.engine.state.in_trial_mode)
        self.assertEqual(read_json(path)["clearAP"], 1)
        self.assertEqual(
            self.bbc.set_battle_count.call_args_list, [call(0), call(1), call(0)]
        )

    def test_trial_limits(self):
        self.cfg.pillars[0]["presets"] = [
            dict(script=str(self.sample), trial_required=True)
        ]
        self.engine = self.build()
        self.now = self.cfg.timeouts.trial_battle_max_sec
        self.assertEqual(self.tick(), "paused_no_comp")
        self.driver.withdraw_battle.assert_called_once()
        self.engine = self.build()
        self.now *= 2
        self.driver.withdraw_battle.return_value = False
        self.assertEqual(self.tick(), "trial_withdraw_failed")
        self.engine = self.build()
        self.driver.battle_succeeded.return_value = False
        self.assertEqual(self.tick("次数已达"), "count_done")
        self.bbc.start_and_confirm.assert_not_called()

    def test_pillars(self):
        for name in ("B", "C", "D"):
            self.cfg.pillars.append(
                dict(name=name, enabled_for_raid=name != "D", script=str(self.sample))
            )
        self.driver.is_pillar_alive.side_effect = [False, True]
        self.driver.find_any_alive_pillar.side_effect = ["D", None]
        self.engine = self.build()
        for name in ("C", "D"):
            self.assertEqual(self.tick("讨伐完成"), "switched_pillar")
            self.assertEqual(self.engine.state.active_pillar, name)
        self.assertEqual(self.tick("压制完成"), "all_pillars_cleared")

    def test_no_comp(self):
        self.driver.find_any_alive_pillar.return_value = "unknown"
        self.assertEqual(self.tick("已被击败"), "paused_no_comp")
        self.assertEqual(self.journal.read_status()["state"], "paused")

    def test_wipes(self):
        self.driver.screen_state.return_value = dict(
            state="battle_wipe", command_spells_available=3
        )
        self.assertEqual(self.tick(), "rescued_with_command_spell")
        self.assertEqual(self.tick(), "blueprint_switched_resumed")
        self.driver.use_command_spell_continue.assert_called_once()
        self.driver.withdraw_battle.assert_called_once()
        self.assertEqual(
            self.engine.healer.handle_battle_wipe(0, 0), "withdrawn_switch_comp"
        )
        self.cfg.redlines.allow_saint_quartz_continue = True
        with self.assertRaises(RuntimeError):
            self.engine.healer.handle_battle_wipe(0, 3)
        self.driver.use_saint_quartz_continue.assert_not_called()

    def test_recovery(self):
        ctl = Mock()
        healer = SelfHealer(self.cfg, self.driver, self.bbc, self.journal, ctl)
        for action in ("restart_mumu", "restart_game"):
            ctl.missing.return_value = action
            self.assertEqual(healer.recover_missing_process(), action)
            ctl.restore_missing.assert_called_with(action)
        ctl.missing.return_value = "restart_bbc"
        with patch("setup_lab.validate") as validate:
            self.assertEqual(healer.recover_missing_process(), "restart_bbc")
            validate.assert_called_once_with(ROOT / "runtime/bbc-lab")
            ctl.launch_bbc.assert_called_once_with(
                ROOT / "runtime/bbc-lab/dist/BBchannel64/BBchannel.exe"
            )
            validate.side_effect = ValueError
            with self.assertRaises(ValueError):
                healer.recover_missing_process()
            self.assertEqual(ctl.launch_bbc.call_count, 1)
        self.assertEqual(ctl.restore_missing.call_count, 2)

    def test_missing_before_notice(self):
        self.driver.process_ctl = Mock()
        self.driver.process_ctl.missing.return_value = "restart_game"
        self.engine = self.build()
        self.bbc.read_and_dismiss_notice.side_effect = RuntimeError()
        self.assertEqual(self.tick(), "restart_game")
        self.driver.process_ctl.restore_missing.assert_called_once_with("restart_game")

    def test_network_and_support(self):
        self.driver.screen_state.return_value = "network_error"
        self.assertEqual(self.tick(), "network_retried")
        self.driver.retry_network.assert_called_once()
        self.driver.screen_state.return_value = "support_search"
        self.assertEqual(self.tick(), "running")
        self.now = self.cfg.timeouts.support_search_max_sec
        self.assertEqual(self.tick(), "blueprint_switched_resumed")
        self.driver.abort_support_search.assert_called_once()

    def test_stall(self):
        self.driver.screen_state.return_value = "battle"
        self.assertEqual(self.tick(), "running")
        self.now = self.cfg.timeouts.battle_stall_max_sec + 1
        self.brain.decide.return_value = dict(certain=True, action="wait")
        self.assertEqual(self.tick(), "observing_stall")
        budget = self.brain.decide.call_args.kwargs["budget"]
        self.brain.decide.side_effect = BudgetExceededError()
        self.assertEqual(self.tick(), "budget_exceeded")
        self.assertIs(self.brain.decide.call_args.kwargs["budget"], budget)

    def test_stop_and_pause(self):
        for text, result in (
            ("用户退出", "user_stopped"),
            ("AP不足", "ap_empty"),
            ("次数用完", "count_done"),
        ):
            self.engine = self.build()
            self.assertEqual(self.tick(text), result)
            self.assertEqual(self.engine.run_loop(2), result)
        (self.cfg.runtime / "STOP").touch()
        self.assertEqual(self.tick("满仓"), "stopped")
        self.driver.enter_sell_screen.assert_not_called()

    def test_patrol(self):
        def check(now):
            return patrol_check(self.config_path, now=now)["reason"]

        self.assertEqual(check(0), "missing_status")
        self.assertEqual(self.engine.run_loop(1), "running")
        now = self.journal.read_status()["updated_epoch"]
        self.assertEqual(check(now + 300), "running_healthy")
        self.assertEqual(check(now + 301), "stale")
        pool = WorkspacePool(
            self.cfg.codex.workspaces, self.cfg.runtime / "codex_workspaces.json"
        )
        pool.mark_quota_exhausted("default", "quota", now=now)
        self.assertEqual(check(now), "all_workspaces_exhausted")
        self.journal.status_path.write_text("{")
        self.assertIsNone(self.journal.read_status())

    def cli(self, cmd, *args):
        return subprocess.run(
            [sys.executable, "v2.py", cmd, *args],
            cwd=ROOT,
            capture_output=True,
            encoding="utf8",
            timeout=30,
        )

    def test_exhausted(self):
        self.brain.decide.side_effect = AllWorkspacesExhaustedError()
        self.assertEqual(self.tick("???"), "all_workspaces_exhausted")
        result = self.cli("patrol-check", "--config", str(self.config_path))
        self.assertEqual(result.returncode, 2)
        report = json.loads(result.stdout)
        self.assertEqual(report["action_needed"], "inspect_and_recover")
        self.assertEqual(report["reason"], "all_workspaces_exhausted")

    def test_cli(self):
        if (ROOT / self.cfg.account_dump_path).is_file():
            report = self.cli("preflight")
            self.assertEqual(report.returncode, 0, report.stderr)
            self.assertEqual(json.loads(report.stdout)["master_equip_id"], 17)
        self.cfg.pillars = []
        atomic_json(self.config_path, asdict(self.cfg))
        args = ("--config", str(self.config_path))
        self.assertEqual(self.cli("run", *args, "--once").returncode, 2)
        self.journal.write_status("running")
        self.assertEqual(self.cli("patrol-check", *args).returncode, 0)
        self.assertEqual(
            json.loads(self.cli("status", *args).stdout)["state"], "running"
        )
        import v2
        with patch("guardian_v2.config.ROOT", self.root), patch("builtins.print"):
            self.assertEqual(v2.main(["stop", *args]), 0)
        self.assertTrue((self.root / "runtime/stop").is_file())
        self.assertTrue((self.cfg.runtime / "STOP").is_file())
        self.assertEqual(patrol_check(self.config_path)["reason"], "paused")

    def test_stop_during_confirmation(self):
        self.driver.has_eligible_exp_cards.return_value = True

        def interrupt():
            self.cfg.runtime.mkdir(exist_ok=True)
            (self.cfg.runtime / "STOP").touch()
            return True

        self.driver.verify_sell_confirm_safe.side_effect = interrupt
        self.assertEqual(self.tick("满仓"), "stopped")
        self.driver.cancel_sell_confirm.assert_called_once()
        self.driver.confirm_sell_batch.assert_not_called()
        self.bbc.start_and_confirm.assert_not_called()

    def test_missing_driver_gate(self):
        del self.driver.enter_sell_screen
        self.assertEqual(self.tick("满仓"), "driver_hook_unavailable")
        self.bbc.start_and_confirm.assert_not_called()

    def test_rejected_unknown_action(self):
        self.brain.decide.return_value = {"certain": True, "action": "tap"}
        self.assertEqual(self.tick("???"), "needs_review")
        self.driver.tap.assert_not_called()

    def test_multi_bond(self):
        self.driver.current_party_svt_ids.return_value[0] = 2800100
        self.driver.detect_max_bond_slots.return_value = [0, 4]
        self.assertEqual(self.tick("羁绊满级"), "backline_swapped_resumed")
        self.driver.apply_dreamfire_or_continue.assert_called_once_with(2800100)
        self.driver.replace_party_slot.assert_called_once()
        self.bbc.start_and_confirm.assert_called_once()

    def test_unresolved_bond(self):
        self.driver.detect_max_bond_slots.return_value = [0]
        self.assertEqual(self.tick("奥伯龙羁绊满级"), "unresolved_max_bond")
        self.driver.apply_dreamfire_or_continue.assert_not_called()

    def test_pillar_provider(self):
        self.driver.find_any_alive_pillar.return_value = "extra"
        provider = Mock(return_value=(self.bp, self.sample))
        self.engine = self.build(tier3_provider=provider)
        self.assertEqual(self.tick("已被击败"), "switched_pillar")
        self.assertTrue(self.engine.state.in_trial_mode)
        self.bbc.set_battle_count.assert_called_once_with(1)
        provider.assert_called_once_with("extra", self.db, self.cfg)

    def test_sample_guard_offline(self):
        import v2

        self.cfg.pillars[0]["enabled_for_raid"] = False
        atomic_json(self.config_path, asdict(self.cfg))
        with patch.object(v2, "BBCController", return_value=self.bbc), patch.object(
            v2, "load_box", return_value=self.db
        ), patch("builtins.print"):
            self.assertEqual(
                v2.main(
                    [
                        "run",
                        "--once",
                        "--allow-sample",
                        "--config",
                        str(self.config_path),
                    ],
                    lambda *_: self.driver,
                ),
                0,
            )
        self.assertFalse(read_json(self.config_path)["pillars"][0]["enabled_for_raid"])
        self.assertEqual(self.journal.read_status()["state"], "running")
