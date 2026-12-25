"""Offline-capable visual checks and native EXP sale driver (1280 x 720 BGR)."""

import time
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

from .config import ROOT, is_stop_requested, read_json
from .sell_flow import NoMoreSelectableExpError, SellSafetyError

TEMPLATES = ROOT / "runtime/v2/templates"
ROW1_XS = (136, 270, 404, 538, 672, 806, 940)
ROW1_Y, BOTTOM_X, BOTTOM_Y = 248, 940, 695


def _valid(frame):
    return (
        isinstance(frame, np.ndarray)
        and frame.shape == (720, 1280, 3)
        and frame.dtype == np.uint8
    )


class TemplateBank(dict):
    def __init__(self, templates_dir=None):
        super().__init__()
        for path in Path(templates_dir or TEMPLATES / "sell").glob("*.png"):
            data = np.frombuffer(path.read_bytes(), np.uint8)
            if data.size:
                self[path.stem] = cv2.imdecode(data, cv2.IMREAD_COLOR)


@lru_cache(None)
def _bank(folder):
    return TemplateBank(folder)


def _match(image, template, threshold):
    if template is None or template.ndim != 3 or template.size == 0:
        return None
    h, w = template.shape[:2]
    if (
        h > image.shape[0]
        or w > image.shape[1]
        or not cv2.meanStdDev(template)[1].any()
    ):
        return None
    scores = cv2.matchTemplate(image, template, cv2.TM_CCOEFF_NORMED)
    _, score, _, point = cv2.minMaxLoc(scores)
    return point if score >= threshold else None


def _template(bank, name):
    if bank is None:
        bank = _bank(TEMPLATES / "sell")
    return bank.get(name, bank.get(name + ".png"))


def _found(frame, bank, name, y1, y2, x1, x2, threshold=0.72):
    return (
        _valid(frame)
        and _match(frame[y1:y2, x1:x2], _template(bank, name), threshold) is not None
    )


def is_sell_screen(frame, templates=None):
    return _found(frame, templates, "sell_header", 0, 80, 990, 1280)


def is_shop_screen(frame, templates=None):
    return _found(frame, templates, "shop_burn_btn", 275, 425, 550, 1250, 0.78)


def is_terminal_screen(frame, templates=None):
    return _found(frame, templates, "terminal_header", 0, 85, 990, 1280, 0.78)


def is_ordeal_call_screen(frame, templates=None) -> bool:
    return _found(frame, templates, "ordeal_call_header", 0, 88, 990, 1280, 0.75)


def is_support_screen(frame, templates=None):
    return _found(frame, templates, "support_header", 0, 85, 990, 1280, 0.78)


def is_raid_map_screen(frame):
    return _found(
        frame, _bank(TEMPLATES / "raid"), "sidebar_all", 75, 420, 0, 205, 0.72
    )


def _warm(area, blue_limit, delta):
    b, _, r, _ = cv2.mean(area)
    return r >= 175 and b <= blue_limit and r - b >= delta


def is_servant_tab_active(frame):
    return _valid(frame) and _warm(frame[100:155, 25:175], 110, 90)


def is_filter_button_active(frame):
    return _valid(frame) and _warm(frame[105:148, 945:1025], 100, 100)


def is_decide_button_enabled(frame):
    return _valid(frame) and bool(frame[645:700, 1065:1245].mean() >= 170)


def find_kind_section_y(frame, templates=None):
    if _valid(frame):
        point = _match(
            frame[100:560, 250:1030], _template(templates, "filter_kind_title"), 0.72
        )
        if point is not None:
            return 100 + point[1] + 88
    return None


def is_kind_exp_only(frame, row_y):
    if not _valid(frame) or not 122 <= row_y <= 538:
        return False
    row = frame[row_y - 22 : row_y + 22]
    for x in (345, 775):
        b, _, r, _ = cv2.mean(row[:, x : x + 160])
        if not (b >= 140 and r <= 105 and b - r >= 60):
            return False
    rgb = cv2.mean(row[:, 560:720])[:3]
    return min(rgb) >= 175 and max(rgb) - min(rgb) <= 25


def has_zero_rare_prisms_panel(frame, templates=None):
    if not _valid(frame):
        return False
    prefix = cv2.cvtColor(frame[572:612, 1140:1212], cv2.COLOR_BGR2GRAY)
    return bool((prefix > 180).sum() <= 6) and _found(
        frame, templates, "rare_prism_zero_panel", 572, 612, 1215, 1252, 0.85
    )


def is_sell_confirm_modal(frame, templates=None):
    return _found(frame, templates, "confirm_title", 15, 95, 500, 780, 0.78) and all(
        frame[600:650, x : x + 200].mean() >= 170 for x in (340, 740)
    )


def verify_confirm_zero_rare_prisms(frame, templates=None):
    if not is_sell_confirm_modal(frame, templates):
        return False
    band = frame[460:545, 240:1100]
    template = _template(templates, "confirm_rare_prism_zero")
    point = _match(band, template, 0.82)
    if point is None:
        return False
    # The label alone can dominate correlation. Check the digit in the shipped crop.
    if template.shape[:2] == (45, 215):
        x, y = point
        digit = template[14:39, 144:162]
        return _match(band[y + 14 : y + 39, x + 144 : x + 162], digit, 0.90) is not None
    return True


def has_visible_cards(frame):
    if not _valid(frame):
        return False
    for area in (frame[185:650, 75:1005], frame[190:310, 78:194]):
        gray = cv2.cvtColor(area, cv2.COLOR_BGR2GRAY)
        if (gray > 165).mean() > 0.08:
            return True
    return False


def is_grid_stationary(prev_frame, cur_frame, *, threshold=2.0):
    if not (_valid(prev_frame) and _valid(cur_frame)):
        return False
    return all(
        cv2.absdiff(prev_frame[y:z, x:u], cur_frame[y:z, x:u]).mean() <= threshold
        for y, z, x, u in ((185, 650, 75, 1005), (160, 670, 995, 1045))
    )


def _white(area, minimum=175):
    channels = cv2.mean(area)[:3]
    return sum(channels) / 3 >= minimum and max(channels) - min(channels) <= 35


def _has_completion_button(frame):
    return _white(frame[600:648, 540:740])


def _has_qp_cap_modal(frame):
    if not _valid(frame):
        return False
    b, _, r, _ = cv2.mean(frame[120:520, 200:1080])
    if b < 80 or b <= r + 25:
        return False
    for x, u in ((235, 440), (530, 745), (830, 1040)):
        if not _white(frame[538:582, x:u], 155):
            return False
    for x in (480, 780):
        gb, gg, gr, _ = cv2.mean(frame[538:582, x : x + 25])
        if gb <= gr + 20 or (gb + gg + gr) / 3 >= 145:
            return False
    return True


def detect_full_servant_box_popup(frame):
    if not _valid(frame):
        return False
    b, _, r, _ = cv2.mean(frame[120:620, 200:1080])
    if b < 90 or b <= r + 30 or not _white(frame[535:580, 535:745]):
        return False
    for x, u in ((235, 440), (530, 745), (830, 1040)):
        if not _white(frame[445:495, x:u]):
            return False
    for x in (480, 780):
        b, g, r, _ = cv2.mean(frame[445:495, x : x + 25])
        if b <= r + 25 or (b + g + r) / 3 >= 140:
            return False
    b, g, r = cv2.split(frame[360:415, 480:720].astype(np.int16))
    return bool(((r >= 165) & (r - g >= 70) & (r - b >= 70)).sum() >= 80)


def _filter_modal(frame):
    return _white(frame[610:655, 140:310], 150) and _white(frame[610:655, 980:1110])


class FastExpSellDriver:
    def __init__(
        self,
        config,
        ipc,
        *,
        coords_path=None,
        templates_dir=None,
        templates=None,
        dry_run=False,
        sleeper=time.sleep,
        clock=time.monotonic,
        verify_timeout=12.0
    ):
        self.config, self.ipc = config, ipc
        self.coords_path = (
            Path(coords_path) if coords_path else config.runtime / "raid_coords.json"
        )
        self.templates = TemplateBank(templates_dir) if templates is None else templates
        self.dry_run = dry_run
        self.sleep, self.clock, self.timeout = sleeper, clock, verify_timeout
        self._all_locked_remaining = False
        self._batches_sold = 0
        self.require_popup = False

    def stop_requested(self):
        return is_stop_requested(self.config)

    def _guard(self):
        if self.stop_requested():
            raise SellSafetyError("STOP requested")

    def screenshot(self):
        frame = self.ipc.capture_bgr()
        if not _valid(frame):
            raise SellSafetyError("expected 1280x720 BGR")
        return frame

    def tap(self, x, y, delay=0.8):
        self._guard()
        self.ipc.tap(x, y, delay_sec=delay)

    def swipe(self, x1, y1, x2, y2, ms=400, delay=0.8):
        self._guard()
        self.ipc.swipe(
            x1,
            y1,
            x2,
            y2,
            duration_sec=ms / 1000,
            delay_sec=delay,
            stop_fn=self.stop_requested,
        )

    def _wait(self, predicate, *, during_cancel=False):
        deadline = self.clock() + self.timeout
        while True:
            frame = self.screenshot()
            if predicate(frame):
                return frame
            if (
                not during_cancel and self.stop_requested()
            ) or self.clock() >= deadline:
                return None
            self.sleep(0.15)

    def _sell(self, f):
        return is_sell_screen(f, self.templates)

    def _inventory(self, f):
        return self._sell(f) and is_servant_tab_active(f) and is_filter_button_active(f)

    def enter_sell_screen(self):
        frame = self.screenshot()
        if self.require_popup and not detect_full_servant_box_popup(frame):
            return False
        if self._sell(frame):
            return True
        popup = detect_full_servant_box_popup(frame)
        if popup:
            self.tap(340, 470)
        elif is_shop_screen(frame, self.templates):
            self.tap(870, 350)
        else:
            return False
        frame = self._wait(
            lambda f: self._sell(f) and (not popup or is_servant_tab_active(f))
        )
        return frame is not None

    def ensure_exp_unlocked_filter(self, rarities):
        if sorted(rarities) != [1, 2, 3, 4, 5]:
            return False
        if any(
            _template(self.templates, name) is None
            for name in (
                "filter_kind_title",
                "confirm_title",
                "rare_prism_zero_panel",
                "confirm_rare_prism_zero",
            )
        ):
            return False
        frame = self.screenshot()
        if not self._sell(frame):
            return False
        if not is_servant_tab_active(frame):
            self.tap(100, 128)
            frame = self.screenshot()
        if not self._sell(frame) or not is_servant_tab_active(frame):
            return False
        # A cancelled preview can leave an old selection on the grid.
        if is_decide_button_enabled(frame):
            self.tap(1155, 240)
            frame = self.screenshot()
            if (
                not self._sell(frame)
                or not is_servant_tab_active(frame)
                or is_decide_button_enabled(frame)
            ):
                return False
        self.tap(985, 128)
        if not _filter_modal(self.screenshot()):
            return False
        self.tap(225, 635, 0.6)
        for step in range(7):
            frame = self.screenshot()
            if not _filter_modal(frame):
                return False
            row = find_kind_section_y(frame, self.templates)
            if row is not None and row <= 538:
                break
            if step < 6:
                self.swipe(640, 500, 640, 220, 350, 0.6)
        else:
            self.tap(795, 635)
            return False
        self.tap(640, row, 0.5)
        frame = self.screenshot()
        if not _filter_modal(frame):
            return False
        if find_kind_section_y(frame, self.templates) != row or not is_kind_exp_only(
            frame, row
        ):
            self.tap(795, 635)
            return False
        self.tap(1050, 635, delay=1.2)
        self._all_locked_remaining = False
        frame = self.screenshot()
        return self._inventory(frame) and not is_decide_button_enabled(frame)

    def has_eligible_exp_cards(self):
        if self._all_locked_remaining:
            return False
        frame = self.screenshot()
        if not self._inventory(frame) or is_decide_button_enabled(frame):
            return None
        return has_visible_cards(frame)

    def _selection_ready(self):
        self._guard()
        frame = self.screenshot()
        if not self._inventory(frame):
            raise SellSafetyError("lost EXP inventory")
        if not is_decide_button_enabled(frame):
            return False
        if not has_zero_rare_prisms_panel(frame, self.templates):
            self.tap(1155, 240)
            raise SellSafetyError("non-zero rare prisms on selection panel")
        return True

    def select_exp_batch(self):
        for idx, start in enumerate(ROW1_XS):
            # A late selection turns a second long-press into a deselect drag.
            if idx > 0 and self._selection_ready():
                return 1
            self._guard()
            engage = ROW1_XS[idx + 1] if idx + 1 < len(ROW1_XS) else ROW1_XS[idx - 1]
            result = self.ipc.drag_select_to_bottom(
                start,
                ROW1_Y,
                engage,
                BOTTOM_X,
                BOTTOM_Y,
                is_stationary_fn=is_grid_stationary,
                stop_fn=self.stop_requested,
            )
            if result.stopped or not result.engaged:
                raise SellSafetyError("drag interrupted")
            deadline = self.clock() + 1.0
            while True:
                if self._selection_ready():
                    return 1  # Lower bound, not an OCR count.
                remaining = deadline - self.clock()
                if remaining <= 0:
                    break
                self.sleep(min(0.1, remaining))
        self._all_locked_remaining = True
        raise NoMoreSelectableExpError()

    def _confirm(self, f):
        return is_sell_confirm_modal(f, self.templates)

    def open_sell_confirm(self):
        try:
            self.tap(1155, 672)
            # If STOP arrived while opening, still locate the modal for cancellation.
            return self._wait(self._confirm, during_cancel=True) is not None
        except Exception:
            self.cancel_sell_confirm()
            raise

    def verify_sell_confirm_safe(self):
        return verify_confirm_zero_rare_prisms(self.screenshot(), self.templates)

    def cancel_sell_confirm(self):
        if not self._confirm(self.screenshot()):
            return False
        # Cancellation alone is allowed after STOP.
        self.ipc.tap(440, 625, delay_sec=0.8)
        return (
            self._wait(lambda f: not self._confirm(f), during_cancel=True) is not None
        )

    def confirm_sell_batch(self):
        if (
            self.dry_run
            or self.stop_requested()
            or not self.verify_sell_confirm_safe()
            or self.stop_requested()
        ):
            self.cancel_sell_confirm()
            return False
        self.ipc.tap(845, 625, delay_sec=1.8)
        self._guard()
        frame = self._wait(
            lambda f: self._confirm(f)
            or self._inventory(f)
            or _has_completion_button(f)
            or _has_qp_cap_modal(f)
        )
        if frame is None or self._confirm(frame):
            return False
        if _has_qp_cap_modal(frame):
            self.tap(940, 560, delay=1.8)
            frame = self._wait(
                lambda f: self._inventory(f) or _has_completion_button(f)
            )
            if frame is None:
                return False
        if not self._inventory(frame):
            self.tap(640, 625, delay=1.2)
            frame = self._wait(self._inventory)
        if frame is None or is_decide_button_enabled(frame):
            return False
        self._batches_sold += 1
        return True

    def return_to_pillar(self, active_pillar):
        coords = read_json(self.coords_path)["map_screen"]
        target = next(
            (
                p
                for p in coords["sidebar_pillars"]
                if active_pillar in (p["name"], p["lb"])
            ),
            None,
        )
        if target is None:
            return False

        def terminal(f):
            return is_terminal_screen(f, self.templates)

        def chapter_screen(f):
            return terminal(f) or is_ordeal_call_screen(f, self.templates)

        def destination(f):
            return chapter_screen(f) or is_raid_map_screen(f)

        frame = self.screenshot()
        if self._sell(frame):
            self.tap(85, 45)
            frame = self._wait(
                lambda f: is_shop_screen(f, self.templates) or destination(f)
            )
        if is_shop_screen(frame, self.templates):
            self.tap(85, 45)
            frame = self._wait(destination)
        if terminal(frame):
            self.tap(850, 220, 2.5)
            frame = self._wait(destination)
        if chapter_screen(frame):
            self.tap(850, 195, 3.5)
            frame = self._wait(is_raid_map_screen)
        if not is_raid_map_screen(frame):
            return False
        self.tap(*target["tap"], delay=1.5)
        raid = _bank(TEMPLATES / "raid")
        index = target.get("index")
        name = f"quest_card_lb{index}" if index is not None else None
        before_panel = self.screenshot()
        if not is_raid_map_screen(before_panel):
            return False

        def panel_open(f):
            if name and _template(raid, name) is not None:
                return _found(f, raid, name, 95, 330, 610, 1250, 0.70)
            x1, y1, x2, y2 = coords["quest_card_roi"]
            before = before_panel[y1:y2, x1:x2]
            after = f[y1:y2, x1:x2]
            if not after.size or cv2.absdiff(before, after).mean() < 15.0:
                return False
            gray = cv2.cvtColor(after, cv2.COLOR_BGR2GRAY)
            return (gray >= 170).mean() >= 0.05

        self.tap(640, 320, 1.8)
        if self._wait(panel_open) is None:
            return False
        self.tap(*coords["quest_card_primary"])
        return self._wait(lambda f: is_support_screen(f, self.templates)) is not None
