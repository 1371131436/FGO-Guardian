"""Only driver-verified, unlocked EXP may pass both sale gates."""

from dataclasses import dataclass
from .config import is_stop_requested
from typing import Any, Protocol


class GameDriver(Protocol):
    def screenshot(self) -> Any: ...
    def tap(self, x, y, delay=0.8): ...
    def swipe(self, x1, y1, x2, y2, ms=400, delay=0.8): ...
    def stop_requested(self) -> bool: ...


class SellSafetyError(RuntimeError):
    pass


class NoMoreSelectableExpError(Exception):
    """All seven starting slots were unselectable."""


@dataclass(frozen=True)
class SellSummary:
    batches: int
    total_cards: int
    cleared_all: bool
    returned_to_pillar: bool


class FullBoxClearer:
    def __init__(self, config, driver, journal, brain=None):
        self.config, self.driver, self.journal = config, driver, journal

    def clear_all_exp(
        self,
        active_pillar: str,
        *,
        max_batches: int = 30,
        dry_run: bool = False,
        return_to_pillar: bool = True
    ) -> SellSummary:
        r, d = self.config.redlines, self.driver
        if r.allow_exp_feeding is not False or r.sell_only_exp_unlocked is not True:
            raise SellSafetyError("unsafe EXP policy")
        self.config.validate()

        def stopped():
            return is_stop_requested(self.config) or d.stop_requested()

        if stopped():
            return SellSummary(0, 0, False, False)
        if (
            d.enter_sell_screen() is False
            or d.ensure_exp_unlocked_filter(r.sell_rarities) is not True
        ):
            raise SellSafetyError("unverified EXP/unlocked filter")
        batches = total = 0
        cleared = False
        while not stopped():
            eligible = d.has_eligible_exp_cards()
            if eligible is False:
                cleared = True
                break
            if eligible is not True:
                raise SellSafetyError("unknown inventory")
            if batches >= max_batches:
                break
            try:
                count = d.select_exp_batch()
            except NoMoreSelectableExpError as exc:
                if not batches:
                    raise SellSafetyError("no selectable unlocked EXP cards") from exc
                cleared = True
                break
            if stopped():
                break
            if type(count) is not int or count <= 0 or d.open_sell_confirm() is False:
                raise SellSafetyError("invalid sale selection")
            try:
                safe = d.verify_sell_confirm_safe() is True
                stop = stopped()
            except Exception:
                d.cancel_sell_confirm()
                raise
            if not safe or stop:
                d.cancel_sell_confirm()
                if not safe:
                    raise SellSafetyError(
                        "cannot exclude servants/Fous/CEs/locked cards"
                    )
                return SellSummary(batches, total, False, False)
            if dry_run:
                if d.cancel_sell_confirm() is False:
                    raise SellSafetyError("dry-run cancellation failed")
                self.journal.log_event("sold_exp_dry_run", batch=1, cards=count)
                return SellSummary(1, count, False, False)
            if d.confirm_sell_batch() is False:
                raise SellSafetyError("sale failed")
            batches += 1
            total += count
            self.journal.log_event("sold_exp", batch=batches, cards=count)
        returned = (
            return_to_pillar
            and not stopped()
            and d.return_to_pillar(active_pillar) is not False
        )
        return SellSummary(batches, total, cleared, returned)
