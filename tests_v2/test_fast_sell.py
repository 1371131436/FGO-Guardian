"""No native libraries, live processes, windows or writable game fixtures."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from itertools import count
from pathlib import Path
from unittest.mock import MagicMock, Mock, call, patch

import cv2
import numpy as np

import v2
from guardian_v2 import (
    DragSelectResult,
    FullBoxClearer,
    MuMuIpcClient,
    MuMuIpcError,
    NoMoreSelectableExpError,
    SellSafetyError,
    SellSummary,
    default_config,
    resolve_mumu_dll_path,
    fast_sell as fs,
    sentinel,
)

FIXTURES = fs.ROOT / "runtime/v2"


class FakeDLL:
    def __init__(self):
        self.nemu_connect = Mock(return_value=12)
        self.nemu_disconnect = Mock()
        self.nemu_input_event_touch_down = Mock(return_value=0)
        self.nemu_input_event_touch_up = Mock(return_value=0)
        self.sizes = []

    def nemu_capture_display(self, handle, display, size, w, h, pixels):
        self.sizes.append(size)
        w[0], h[0] = 1, 2
        if size:
            pixels[:] = [1, 2, 3, 255, 4, 5, 6, 255]
        return 0


class NativeTests(unittest.TestCase):
    def setUp(self):
        self.dll = FakeDLL()
        self.now = 0
        self.client = MuMuIpcClient(
            dll=self.dll, clock=lambda: self.now, sleeper=self.advance
        )
        self.client.connect()
        self.addCleanup(self.client.close)
        self.down = self.dll.nemu_input_event_touch_down
        self.up = self.dll.nemu_input_event_touch_up

    def advance(self, t):
        self.now += t

    def drag(self, **kwargs):
        return self.client.drag_select_to_bottom(136, 248, 270, 940, 695, **kwargs)

    def test_paths(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(MuMuIpcError):
                resolve_mumu_dll_path(root)
            for folder in ("nx_device/12.0/shell/sdk", "nx_main/sdk"):
                path = Path(root) / folder / "external_renderer_ipc.dll"
                path.parent.mkdir(parents=True)
                path.touch()
                self.assertEqual(resolve_mumu_dll_path(root), path)

    def test_capture(self):
        with self.client as c:
            frame = c.capture_bgr()
            np.testing.assert_array_equal(frame, [[[6, 5, 4]], [[3, 2, 1]]])
            self.assertEqual(frame.dtype, np.uint8)
            self.assertEqual(self.dll.sizes, [0, 8])
        self.client.close()
        self.dll.nemu_disconnect.assert_called_once_with(12)
        self.dll.nemu_connect.return_value = -1
        with self.assertRaises(MuMuIpcError):
            self.client.connect()

    def test_errors(self):
        for rc in (0, -1):
            self.dll.nemu_capture_display = Mock(return_value=rc)
            with self.assertRaises(MuMuIpcError):
                self.client.capture_bgr()
        self.down.return_value = 1
        for method, args in [
            (self.client.tap, (1, 2)),
            (self.client.swipe, (1, 2, 3, 4)),
            (self.drag, ()),
        ]:
            with self.assertRaises(MuMuIpcError):
                method(*args)
        self.assertEqual(self.up.call_count, 3)

    def test_single_drag(self):
        self.client.sleep = Mock(side_effect=self.advance)
        result = self.drag(is_stationary_fn=lambda a, b: True)
        self.assertEqual(self.client.sleep.call_args_list[0], call(0.80))
        self.assertTrue(result.engaged and result.stationary_reached)
        self.assertGreaterEqual(result.scroll_polls, 6)
        self.assertLess(result.duration_sec, 3 + 0.08 + 0.55)
        self.assertEqual(self.down.call_args_list[8], call(12, 0, 270, 248))
        path = [c.args[2:] for c in self.down.call_args_list]
        row = [940, 806, 672, 538, 404, 270, 136, 270, 404, 538, 672, 806, 940]
        self.assertEqual(
            path[-17:],
            [(940, 695), (940, 682), (940, 670), (940, 658)]
            + [(x, 645) for x in row],
        )
        self.up.assert_called_once()

    def test_drag_settles_around_release(self):
        events = Mock()
        self.client.sleep = events.sleep
        events.sleep.side_effect = self.advance
        events.attach_mock(Mock(wraps=self.client.touch_up), "release")
        self.client.touch_up = events.release
        self.drag(max_scroll_sec=0, hold_end_sec=0.12, release_delay_sec=0.64)
        self.assertEqual(
            events.mock_calls[-3:], [call.sleep(0.12), call.release(), call.sleep(0.64)]
        )

    def test_default_scroll_limit(self):
        polls = []

        def capture():
            polls.append(self.now)
            return self.client.capture_bgr()

        result = self.drag(
            frame_fn=capture, is_stationary_fn=lambda a, b: False,
            sweep_bottom_x_range=None,
        )
        self.assertFalse(result.stationary_reached)
        self.assertAlmostEqual(result.duration_sec - polls[0], 18.0 + 0.08 + 0.55)

    def test_interrupt_and_error(self):
        result = self.drag(stop_fn=lambda: self.now >= 1.5)
        self.assertTrue(result.stopped)
        self.assertGreater(result.scroll_polls, 0)
        self.down.assert_called_with(12, 0, 940, 695)
        with self.assertRaises(ValueError):
            self.drag(frame_fn=Mock(side_effect=ValueError))
        self.assertEqual(self.up.call_count, 2)

    def test_timeout_and_swipe(self):
        result = self.drag(
            max_scroll_sec=0.5,
            sweep_bottom_x_range=None,
            is_stationary_fn=lambda a, b: False,
        )
        self.assertFalse(result.stationary_reached)
        self.assertEqual(result.scroll_polls, 2)
        self.client.swipe(10, 10, 40, 10, steps=3)
        self.down.assert_called_with(12, 0, 40, 10)
        self.assertEqual(self.up.call_count, 2)


def blank():
    return np.zeros((720, 1280, 3), np.uint8)


def popup():
    f = blank()
    f[120:620, 200:1080] = (165, 80, 20)
    for x, u in ((235, 440), (530, 745), (830, 1040)):
        f[445:495, x:u] = 208
    f[535:580, 535:745] = 211
    f[370:385, 500:520] = (10, 20, 200)
    return f


def fixture(name):
    if not (FIXTURES / "templates/sell").is_dir():
        raise unittest.SkipTest("no sell templates")
    path = FIXTURES / (name + ".png")
    if not path.is_file():
        raise unittest.SkipTest(name)
    return cv2.imread(str(path))


class VisionTests(unittest.TestCase):
    def test_live_post_burn(self):
        path = FIXTURES / "live_post_burn.png"
        if not path.is_file():
            self.skipTest(path.name)
        frame = cv2.imread(str(path))
        self.assertIsNotNone(frame)
        self.assertTrue(fs._has_completion_button(frame))
        self.assertFalse(fs.is_sell_confirm_modal(frame))

    def test_popup(self):
        self.assertTrue(fs.detect_full_servant_box_popup(popup()))
        for y, x in [
            (450, 240),
            (450, 540),
            (450, 840),
            (540, 540),
            (370, 500),
            (450, 480),
        ]:
            f = popup()
            f[y : y + 40, x : x + 160] = 0
            self.assertFalse(fs.detect_full_servant_box_popup(f))
        self.assertFalse(fs.detect_full_servant_box_popup(blank()[:360]))

    def test_gate_colors(self):
        f = blank()
        self.assertFalse(fs.has_visible_cards(f))
        f[100:155, 25:175] = (70, 121, 220)
        f[105:148, 945:1025] = (49, 132, 228)
        self.assertTrue(fs.is_servant_tab_active(f) and fs.is_filter_button_active(f))
        f[293:337, 345:935] = (189, 108, 58)
        f[293:337, 560:720] = 206
        self.assertTrue(fs.is_kind_exp_only(f, 315))
        for x in (345, 560, 775):
            bad = f.copy()
            bad[293:337, x : x + 160] = 120
            self.assertFalse(fs.is_kind_exp_only(bad, 315))

    def test_motion(self):
        self.assertTrue(fs.is_grid_stationary(blank(), blank()))
        for x in (100, 1000):
            f = blank()
            f[185:650, x : x + 40] = 255
            self.assertFalse(fs.is_grid_stationary(blank(), f))

    def test_shifted_text_and_missing_templates(self):
        rng = np.random.default_rng(42)
        f = blank()
        f[600:650, 340:940] = 200
        bank = {}
        for name, x, y, w, h in [
            ("confirm_title", 540, 30, 200, 50),
            ("confirm_rare_prism_zero", 305, 472, 215, 45),
            ("rare_prism_zero_panel", 1215, 572, 37, 40),
        ]:
            bank[name] = rng.integers(0, 255, (h, w, 3), np.uint8)
            f[y : y + h, x : x + w] = bank[name]
        self.assertTrue(fs.verify_confirm_zero_rare_prisms(f, bank))
        self.assertTrue(fs.has_zero_rare_prisms_panel(f, bank))
        f[572:579, 1160] = 255
        f[486:511, 449:467] = 0
        self.assertFalse(fs.has_zero_rare_prisms_panel(f, bank))
        self.assertFalse(fs.verify_confirm_zero_rare_prisms(f, bank))
        self.assertFalse(fs.verify_confirm_zero_rare_prisms(f, {}))
        self.assertFalse(fs.has_zero_rare_prisms_panel(f, {}))

    @unittest.skipUnless((FIXTURES / "templates/sell").exists(), "no sell templates")
    def test_saved_frames(self):
        kind = fixture("sell_filter_kind")
        self.assertTrue(fs.is_kind_exp_only(kind, fs.find_kind_section_y(kind)))
        for name in ("sell_b1_confirm", "sell_confirm1"):
            self.assertTrue(fs.verify_confirm_zero_rare_prisms(fixture(name)))
        self.assertTrue(fs.has_zero_rare_prisms_panel(fixture("sell_b1_grid")))
        self.assertTrue(fs.is_support_screen(fixture("reenter_support2")))
        self.assertTrue(fs.is_terminal_screen(fixture("login_step3")))
        self.assertTrue(fs.is_shop_screen(fixture("current_screen")))
        self.assertTrue(fs.is_raid_map_screen(fixture("planb_map")))
        self.assertFalse(fs.detect_full_servant_box_popup(fixture("sell_grid_all")))


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.cfg = default_config()
        self.cfg.pillars = [dict(name="A", enabled_for_raid=True, presets=["a"])]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg.runtime_dir = tmp.name
        root = patch("guardian_v2.config.ROOT", Path(tmp.name))
        root.start()
        self.addCleanup(root.stop)
        self.journal = Mock()
        self.ipc = Mock()
        self.ipc.drag_select_to_bottom.return_value = DragSelectResult(
            True, 5, True, False, 2
        )
        self.driver = fs.FastExpSellDriver(
            self.cfg,
            self.ipc,
            verify_timeout=0,
            coords_path=FIXTURES / "raid_coords.json",
        )
        self.ctl = Mock()
        self.fake = Mock()
        self.fake.stop_requested.return_value = False
        self.fake.ensure_exp_unlocked_filter.return_value = True
        self.fake.verify_sell_confirm_safe.return_value = True
        self.fake.has_eligible_exp_cards.return_value = True
        self.fake.select_exp_batch.return_value = 1
        self.clearer = FullBoxClearer(self.cfg, self.fake, self.journal)

    def test_dry_run(self):
        self.assertEqual(
            self.clearer.clear_all_exp("A", dry_run=True),
            SellSummary(1, 1, False, False),
        )
        self.fake.cancel_sell_confirm.assert_called_once()
        self.fake.confirm_sell_batch.assert_not_called()
        self.fake.return_to_pillar.assert_not_called()
        self.journal.log_event.assert_called_once_with(
            "sold_exp_dry_run", batch=1, cards=1
        )

    def test_locked_remainder(self):
        self.fake.select_exp_batch.side_effect = [
            NoMoreSelectableExpError,
            1,
            NoMoreSelectableExpError,
        ]
        with self.assertRaises(SellSafetyError):
            self.clearer.clear_all_exp("A")
        self.assertEqual(
            self.clearer.clear_all_exp("A", return_to_pillar=False),
            SellSummary(1, 1, True, False),
        )
        self.fake.return_to_pillar.assert_not_called()

    def test_ce_entry(self):
        f = fixture("sell_grid_all")
        f[100:155, 25:175] = 0
        self.ipc.capture_bgr.side_effect = [popup(), f]
        self.assertFalse(self.driver.enter_sell_screen())
        self.ipc.tap.assert_called_once_with(340, 470, delay_sec=0.8)

    def test_driver_sequence(self):
        self.driver.clock = Mock(side_effect=count())
        grid, kind, selected, confirm, empty = map(
            fixture,
            [
                "sell_grid_all",
                "sell_filter_kind",
                "sell_b1_grid",
                "sell_b1_confirm",
                "sell_smart",
            ],
        )
        self.ipc.capture_bgr.side_effect = [
            grid,
            grid,
            kind,
            kind,
            kind,
            grid,
            grid,
            grid,
            grid,
            selected,
            confirm,
            confirm,
            confirm,
            empty,
            empty,
        ]
        result = FullBoxClearer(self.cfg, self.driver, self.journal).clear_all_exp(
            "A", return_to_pillar=False
        )
        self.assertEqual(result, SellSummary(1, 1, True, False))
        self.assertEqual(
            [c.args[0] for c in self.ipc.drag_select_to_bottom.call_args_list],
            [136, 270],
        )
        self.assertIn(call(1050, 635, delay_sec=1.2), self.ipc.tap.call_args_list)
        self.assertIn(call(845, 625, delay_sec=1.8), self.ipc.tap.call_args_list)

    def test_decide_lights_during_settle_or_before_retry(self):
        selected = blank()
        selected[645:700, 1065:1245] = 255
        self.driver._inventory = Mock(return_value=True)
        for late in (False, True):
            with self.subTest(late=late), patch.object(
                fs, "has_zero_rare_prisms_panel", return_value=True
            ) as check_panel:
                self.ipc.reset_mock()
                now = 0.0
                deadline_seen = False

                def advance(seconds):
                    nonlocal now
                    now += seconds

                def capture():
                    nonlocal deadline_seen
                    if not late:
                        return selected if now >= 0.2 else blank()
                    if deadline_seen:
                        return selected
                    deadline_seen = now >= 1.0
                    return blank()

                self.driver.clock = lambda: now
                self.driver.sleep = advance
                self.ipc.capture_bgr.side_effect = capture
                self.assertEqual(self.driver.select_exp_batch(), 1)
                self.assertAlmostEqual(now, 1.0 if late else 0.2)
                self.ipc.drag_select_to_bottom.assert_called_once()
                check_panel.assert_called_once_with(selected, self.driver.templates)

    def test_filter_failure(self):
        kind = fixture("sell_filter_kind")
        kind[290:340, 345:505] = 210
        self.ipc.capture_bgr.side_effect = [fixture("sell_grid_all"), kind, kind, kind]
        self.assertFalse(self.driver.ensure_exp_unlocked_filter([1, 2, 3, 4, 5]))
        self.ipc.tap.assert_called_with(795, 635, delay_sec=0.8)

    def test_panel_reject_and_exhaustion(self):
        self.driver.clock = Mock(side_effect=count())
        f = fixture("sell_b1_grid")
        f[575:590, 1170] = 250
        self.ipc.capture_bgr.return_value = f
        with self.assertRaises(SellSafetyError):
            self.driver.select_exp_batch()
        self.ipc.tap.assert_called_once_with(1155, 240, delay_sec=0.8)
        self.ipc.capture_bgr.return_value = fixture("sell_grid_all")
        with self.assertRaises(NoMoreSelectableExpError):
            self.driver.select_exp_batch()
        self.assertEqual(self.ipc.drag_select_to_bottom.call_count, 8)

    def test_stop_confirm(self):
        self.ipc.capture_bgr.side_effect = [
            fixture("sell_confirm1"),
            fixture("sell_grid_all"),
        ]
        (self.cfg.runtime / "STOP").touch()
        self.assertFalse(self.driver.confirm_sell_batch())
        self.ipc.tap.assert_called_once_with(440, 625, delay_sec=0.8)

    def test_changed_confirmation(self):
        modal = fixture("sell_b1_confirm")
        modal[490:520, 909:927] = 0
        self.assertTrue(fs.is_sell_confirm_modal(modal))
        self.ipc.capture_bgr.side_effect = [modal, modal, fixture("sell_grid_all")]
        self.assertFalse(self.driver.confirm_sell_batch())
        self.ipc.tap.assert_called_once_with(440, 625, delay_sec=0.8)

    def test_completion_requires_visible_button(self):
        modal = fixture("sell_b1_confirm")
        self.ipc.capture_bgr.side_effect = [modal, blank()]
        self.assertFalse(self.driver.confirm_sell_batch())
        self.ipc.tap.assert_called_once_with(845, 625, delay_sec=1.8)
        done = blank()
        done[600:648, 540:740] = 210
        self.ipc.tap.reset_mock()
        self.driver.timeout = 2
        self.driver.sleep = Mock()
        self.ipc.capture_bgr.side_effect = [modal, done, done, blank(), fixture("sell_grid_all")]
        self.assertTrue(self.driver.confirm_sell_batch())
        self.assertEqual(
            self.ipc.tap.call_args_list,
            [call(845, 625, delay_sec=1.8), call(640, 625, delay_sec=1.2)],
        )

    def test_drag_stop_never_opens_modal(self):
        self.ipc.drag_select_to_bottom.return_value = DragSelectResult(
            True, 1, False, True, 1
        )
        with self.assertRaises(SellSafetyError):
            self.driver.select_exp_batch()
        self.ipc.tap.assert_not_called()

    def test_no_popup_after_dismissal(self):
        self.driver.require_popup = True
        self.ipc.capture_bgr.return_value = fixture("sell_grid_all")
        self.assertFalse(self.driver.enter_sell_screen())
        self.ipc.tap.assert_not_called()

    def test_qp_cap_modal_detector(self):
        modal = np.zeros((720, 1280, 3), dtype=np.uint8)
        modal[120:520, 200:1080] = (140, 60, 40)
        for x, u in ((235, 440), (530, 745), (830, 1040)):
            modal[538:582, x:u] = (170, 170, 170)
        for x in (480, 780):
            modal[538:582, x : x + 25] = (130, 60, 40)
        self.assertTrue(fs._has_qp_cap_modal(modal))
        self.assertFalse(fs._has_qp_cap_modal(blank()))

    def test_navigation(self):
        if not self.driver.coords_path.is_file():
            self.skipTest("no local raid_coords.json")
        self.assertFalse(self.driver.return_to_pillar("missing"))
        self.ipc.capture_bgr.side_effect = map(
            fixture,
            [
                "sell_grid_all",
                "current_screen",
                "login_step3",
                "login_step3",
                "planb_map",
                "planb_map",
                "reenter_questpanel",
                "reenter_support2",
            ],
        )
        self.assertTrue(self.driver.return_to_pillar("Lostbelt-No.1"))
        self.ipc.tap.assert_called_with(925, 195, delay_sec=0.8)

    def test_ordeal_call_transition(self):
        globe = fixture("reenter_map")
        self.assertTrue(fs.is_ordeal_call_screen(globe))
        self.assertFalse(fs.is_terminal_screen(globe))
        raid = fixture("planb_map")
        self.ipc.capture_bgr.side_effect = [
            fixture("login_step3"),
            globe,
            raid,
            raid,
            fixture("reenter_questpanel"),
            fixture("reenter_support2"),
        ]
        self.assertTrue(self.driver.return_to_pillar("Lostbelt-No.1"))
        self.assertEqual(
            self.ipc.tap.call_args_list[:2],
            [call(850, 220, delay_sec=2.5), call(850, 195, delay_sec=3.5)],
        )

    def test_lb5_panel_fallback(self):
        raid = fixture("templates/raid/map_lb1_selected")
        panel = fixture("reenter_questpanel")
        support = fixture("reenter_support2")
        bank = fs.TemplateBank(fs.TEMPLATES / "raid")
        bank.pop("quest_card_lb5", None)
        quest = call(925, 195, delay_sec=0.8)
        with patch.object(fs, "_bank", return_value=bank):
            for label, after, opened, success in [
                ("support", [panel, support], True, True),
                ("unchanged", [raid], False, False),
                ("dark transition", [blank()], False, False),
                ("no support", [panel, panel], True, False),
            ]:
                with self.subTest(label):
                    self.ipc.reset_mock()
                    self.ipc.capture_bgr.side_effect = [raid, raid, *after]
                    self.assertEqual(self.driver.return_to_pillar("弓柱子"), success)
                    self.assertEqual(
                        self.ipc.tap.call_args_list[0], call(95, 288, delay_sec=1.5)
                    )
                    self.assertEqual(quest in self.ipc.tap.call_args_list, opened)

    def test_lb5_specific_template_takes_priority(self):
        raid = fixture("templates/raid/map_lb1_selected")
        panel = fixture("reenter_questpanel")
        bank = fs.TemplateBank(fs.TEMPLATES / "raid")
        bank["quest_card_lb5"] = fixture("sell_grid_all")[115:270, 620:1240]
        with patch.object(fs, "_bank", return_value=bank):
            self.ipc.capture_bgr.side_effect = [raid, raid, panel]
            self.assertFalse(self.driver.return_to_pillar("Lostbelt-No.5"))
            self.ipc.tap.assert_called_with(640, 320, delay_sec=1.8)

    def test_dialog_id_two(self):
        self.ctl.windows.dialogs.side_effect = [[11], [11], [], []]
        with patch.object(sentinel, "w") as win, patch.object(sentinel.time, "sleep"):
            win.GetWindowText.return_value = "脚本停止！"
            win.EnumChildWindows.side_effect = lambda h, cb, _: cb(22, None)
            win.GetClassName.return_value = "Button"
            win.GetDlgCtrlID.return_value = 2
            self.assertEqual(sentinel._dismiss_bbc_dialogs(self.ctl, 8), ["脚本停止！"])
            self.assertEqual(
                win.PostMessage.call_args_list,
                [call(22, 245, 0, 0), call(11, 273, 2, 22)],
            )

    def test_auto_resume(self):
        factory = Mock()
        self.ctl.verify_lab.return_value = (7, 8)

        def run(frame):
            return sentinel._try_auto_sell_and_resume(
                self.cfg,
                self.ctl,
                8,
                active_pillar="A",
                resume_count=42,
                frame_provider=lambda: frame,
                clearer_factory=factory,
                journal=self.journal,
            )

        with patch.object(sentinel, "_dismiss_bbc_dialogs") as dismiss, patch.object(
            sentinel, "_update_patrol_state"
        ) as state, patch.object(sentinel, "w") as win:
            win.IsIconic.return_value = False
            self.assertEqual(run(blank()), (False, {"reason": "not_full_servant_box"}))
            dismiss.assert_not_called()
            factory.return_value.clear_all_exp.return_value = SellSummary(
                1, 1, True, False
            )
            with self.assertRaises(RuntimeError):
                run(popup())
            self.ctl.set_battle_count.assert_not_called()
            factory.return_value.clear_all_exp.return_value = SellSummary(
                1, 1, True, True
            )
            self.assertTrue(run(popup())[0])
            self.ctl.set_battle_count.assert_called_once_with(42)
            self.ctl.start_and_confirm.assert_called_once()
            win.ShowWindow.assert_not_called()
            state.assert_called_once()

    def test_restore_before_resume(self):
        self.ctl.verify_lab.return_value = (7, 8)
        factory = Mock()
        factory.return_value.clear_all_exp.return_value = SellSummary(1, 1, True, True)
        order = Mock()
        with patch.object(sentinel, "_dismiss_bbc_dialogs"), patch.object(
            sentinel, "_update_patrol_state"
        ), patch.object(sentinel, "w") as win, patch.object(
            sentinel.time, "sleep"
        ) as sleep:
            win.IsIconic.return_value = True
            order.attach_mock(win.ShowWindow, "restore")
            order.attach_mock(sleep, "wait")
            order.attach_mock(self.ctl.set_battle_count, "count")
            order.attach_mock(self.ctl.start_and_confirm, "start")
            sentinel._try_auto_sell_and_resume(
                self.cfg,
                self.ctl,
                8,
                active_pillar="A",
                resume_count=42,
                frame_provider=popup,
                clearer_factory=factory,
                journal=self.journal,
            )
            win.IsIconic.assert_called_once_with(7)
            self.assertEqual(
                order.mock_calls,
                [call.restore(7, 4), call.wait(0.4), call.count(42), call.start()],
            )

    def test_watch(self):
        self.ctl.verify_lab.return_value = (7, 8)
        for notice in ("从者已满", "WaitTimeOut", "listupdatebtn.png"):
            self.assertTrue(sentinel._is_full_box_candidate_notice([notice]))
        with patch.object(sentinel, "load_config", return_value=self.cfg), patch.object(
            sentinel, "BBCController", return_value=self.ctl
        ), patch.object(
            sentinel.bbc, "notices", return_value=[(11, "满仓")]
        ), patch.object(
            sentinel, "_emit_alert", side_effect=lambda event, code, **kw: code
        ), patch.object(
            sentinel, "_try_auto_sell_and_resume"
        ) as recover:
            self.assertEqual(sentinel.watch(), 10)
            recover.assert_not_called()
            recover.side_effect = [(True, {}), (False, {})]
            self.assertEqual(sentinel.watch(interval=0, auto_sell_resume=True), 10)
            self.assertEqual(recover.call_count, 2)
            recover.assert_called_with(
                self.cfg, self.ctl, 8, active_pillar="A", resume_count=999
            )
            recover.side_effect = RuntimeError()
            self.assertEqual(sentinel.watch(auto_sell_resume=True), 16)

    def test_cli(self):
        ipc, clearer = MagicMock(), Mock()

        def run(*args):
            out = io.StringIO()
            with patch.object(
                v2, "load_config", return_value=self.cfg
            ), redirect_stdout(out):
                code = v2.main(
                    ["sell-exp", *args],
                    ipc_factory=ipc,
                    sell_driver_factory=Mock(),
                    clearer_factory=clearer,
                    bbc_factory=lambda _: self.ctl,
                )
            self.assertEqual(json.loads(out.getvalue())["ok"], code == 0)
            return code

        self.assertEqual(run("--dry-run", "--resume-bbc"), 2)
        ipc.assert_not_called()
        sale = clearer.return_value.clear_all_exp
        sale.return_value = SellSummary(1, 1, False, False)
        self.assertEqual(run("--dry-run"), 0)
        self.assertEqual(run("--resume-bbc"), 2)
        self.ctl.start_and_confirm.assert_not_called()
        sale.return_value = SellSummary(1, 1, True, True)
        self.assertEqual(run("--resume-bbc", "--count", "78"), 0)
        sale.assert_called_with(
            "A", max_batches=5, dry_run=False, return_to_pillar=True
        )
        self.ctl.set_battle_count.assert_called_once_with(78)
        self.ctl.start_and_confirm.assert_called_once()
