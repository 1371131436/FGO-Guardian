"""Recover missing processes without delegating BBC launch to legacy health."""

import subprocess
import time
from .config import is_stop_requested, ROOT


class SelfHealer:
    def __init__(self, config, driver, bbc_ctl, journal, process_ctl=None):
        self.config, self.driver, self.bbc = config, driver, bbc_ctl
        self.journal, self.process_ctl = journal, process_ctl

    def handle_network_error(self) -> bool:
        if is_stop_requested(self.config):
            return False
        ok = self.driver.retry_network() is not False
        self.journal.log_event("network_retry", success=ok)
        return ok

    def recover_missing_process(self) -> str | None:
        ctl = self.process_ctl
        if ctl is None or is_stop_requested(self.config):
            return None
        action = ctl.missing()
        if not action or self.driver.stop_requested() or is_stop_requested(self.config):
            return None
        if action == "restart_bbc":
            import setup_lab

            lab = ROOT / "runtime/bbc-lab"
            exe = lab / "dist/BBchannel64/BBchannel.exe"
            if lab != setup_lab.LAB or exe.resolve() != exe.absolute():
                raise RuntimeError("unexpected BBC location")
            setup_lab.validate(lab)
            if (
                is_stop_requested(self.config)
                or ctl.missing() != action
                or self.driver.stop_requested()
            ):
                return None
            launcher = getattr(ctl, "launch_bbc", None)
            if launcher:
                if launcher(exe) is False:
                    return None
            else:
                subprocess.Popen([str(exe)], cwd=lab)
        elif action in ("restart_game", "restart_mumu"):
            if not ctl.restore_missing(action):
                return None
        else:
            raise ValueError("unsupported recovery")
        self.journal.log_event(action)
        return action

    def handle_battle_wipe(
        self, consecutive_wipes: int, command_spells_available: int
    ) -> str:
        if is_stop_requested(self.config):
            return "stopped"
        r = self.config.redlines
        if r.allow_saint_quartz_continue is not False:
            raise RuntimeError("Saint Quartz continue prohibited")
        if (
            r.allow_command_spell_continue is True
            and consecutive_wipes == 0
            and command_spells_available >= 3
        ):
            if self.driver.use_command_spell_continue() is False:
                raise RuntimeError("command spell rescue failed")
            self.journal.log_event("command_spell_rescue")
            return "rescued_with_command_spell"
        if self.driver.withdraw_battle() is False:
            raise RuntimeError("withdraw failed")
        self.journal.log_event("battle_withdraw")
        return "withdrawn_switch_comp"

    def check_support_timeout(
        self, searching_since: float, now: float | None = None
    ) -> bool:
        return (
            time.monotonic() if now is None else now
        ) - searching_since >= self.config.timeouts.support_search_max_sec
