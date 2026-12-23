"""Deterministic raid ticks. Driver observations are strings or screen_state dictionaries."""

import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from .box_db import BoxDB, can_use_dreamfire
from .codex_brain import (
    AllWorkspacesExhaustedError,
    BudgetExceededError,
    CodexBrainError,
    IncidentBudget,
)
from .config import is_stop_requested, ROOT, GuardianV2Config, write_sanitized_profile
from .events import RuntimeJournal, classify_notice
from .party_editor import (
    PartyBlueprint,
    SingleSlotPartyEditor,
    blueprint_from_bbc_script,
    profile_copy_name,
)
from .recovery import SelfHealer
from .sell_flow import FullBoxClearer

Tier3Provider = Callable[
    [str, BoxDB, GuardianV2Config], tuple[PartyBlueprint, Path] | None
]


@dataclass
class PillarQueueState:
    pillars: list[str]
    active_index: int = 0
    preset_indices: dict[str, int] = field(default_factory=dict)
    blueprint: PartyBlueprint | None = None
    consecutive_wipes: int = 0
    in_trial_mode: bool = False

    @property
    def active_pillar(self):
        return self.pillars[self.active_index] if self.pillars else None


class GuardianV2Engine:
    def __init__(
        self,
        config,
        box_db,
        bbc_ctl,
        brain,
        driver,
        *,
        clearer=None,
        editor=None,
        healer=None,
        journal=None,
        tier3_provider: Tier3Provider | None = None,
        clock=time.monotonic
    ):
        config.validate()
        self.config, self.db, self.bbc, self.brain, self.driver = (
            config,
            box_db,
            bbc_ctl,
            brain,
            driver,
        )
        self.clock, self.provider = clock, tier3_provider
        self.journal = journal or RuntimeJournal(config.runtime)
        self.clearer = clearer or FullBoxClearer(config, driver, self.journal, brain)
        self.editor = editor or SingleSlotPartyEditor(
            config, box_db, bbc_ctl, driver, self.journal, brain
        )
        self.healer = healer or SelfHealer(
            config, driver, bbc_ctl, self.journal, getattr(driver, "process_ctl", None)
        )
        self.entries = {p["name"]: p for p in config.pillars}
        self.state = PillarQueueState(
            [p["name"] for p in config.pillars if p["enabled_for_raid"]]
        )
        self.halted = self.search_since = self.trial_since = self.stall_since = (
            self.budget
        ) = None
        self.source = None
        if self.state.active_pillar:
            initial = self._preset(0)
            if initial:
                self.state.blueprint, self.source = initial
                self.state.preset_indices[self.state.active_pillar] = 0
                self.state.in_trial_mode = self.state.blueprint.trial_required
                if self.state.in_trial_mode:
                    self.trial_since = clock()

    def _preset(self, index):
        name = self.state.active_pillar
        entry = self.entries.get(name, {})
        # An explicit presets list contains the initial profile at position zero.
        options = entry.get(
            "presets", entry.get("blueprints", [entry] if entry.get("script") else [])
        )
        if index >= len(options):
            return None
        row = options[index]
        if isinstance(row, str):
            row = {"script": row}
        path = ROOT / row["script"]
        return (
            blueprint_from_bbc_script(
                row.get("name", path.stem),
                path,
                self.db,
                reference_image=row.get("image", entry.get("image")),
                trial_required=row.get("trial_required", False),
            ),
            path,
        )

    def _stop(self):
        return is_stop_requested(self.config) or self.driver.stop_requested()

    def _finish(self, result, halt=False):
        s = self.state
        if halt:
            self.halted = result
        state = (
            result
            if result in ("stopped", "all_pillars_cleared")
            else ("paused" if halt else "running")
        )
        fields = dict(
            reason=result,
            pillar=s.active_pillar,
            blueprint=s.blueprint.name if s.blueprint else None,
            in_trial_mode=s.in_trial_mode,
            consecutive_wipes=s.consecutive_wipes,
        )
        if result != "running":
            self.journal.log_event(result, **fields)
        self.journal.write_status(state, **fields)
        return result

    def _resume(self, result, *, count_set=False):
        if self._stop():
            return self._finish("stopped", True)
        if not count_set:
            self.bbc.set_battle_count(int(self.state.in_trial_mode))
        self.bbc.start_and_confirm()
        self.search_since = self.stall_since = self.budget = None
        self.trial_since = self.clock() if self.state.in_trial_mode else None
        return self._finish(result)

    def _switch(self, *, pillar=False):
        if self._stop():
            return self._finish("stopped", True)
        s = self.state
        name = s.active_pillar
        index = (
            s.preset_indices.get(name, 0)
            if pillar
            else s.preset_indices.get(name, -1) + 1
        )
        preset = self._preset(index)
        if preset:
            bp, path = preset
            result = "blueprint_switched_resumed"
        else:
            generated = (
                self.provider(name, self.db, self.config) if self.provider else None
            )
            if not generated:
                return self._finish("paused_no_comp", True)
            bp, path = generated
            bp = replace(bp, trial_required=True, source="tier3")
            result = "tier3_trial_started"
        if self._stop():
            return self._finish("stopped", True)
        self.editor.apply_blueprint(name, bp, path)
        if preset:
            s.preset_indices[name] = index
        s.blueprint, self.source, s.in_trial_mode = bp, path, bp.trial_required
        s.consecutive_wipes = 0
        return self._resume("switched_pillar" if pillar else result, count_set=True)

    def _advance(self):
        s = self.state
        alive = getattr(self.driver, "is_pillar_alive", None)
        for i in range(s.active_index + 1, len(s.pillars)):
            if alive and alive(s.pillars[i]) is False:
                continue
            s.active_index = i
            return self._switch(pillar=True)
        if self.config.keep_farming_while_any_pillar_alive:
            name = self.driver.find_any_alive_pillar()
            if name:
                s.pillars.append(name)
                s.active_index = len(s.pillars) - 1
                return self._switch(pillar=True)
        return self._finish("all_pillars_cleared", True)

    def _bond(self, event):
        bp = self.state.blueprint
        if not bp:
            return self._switch()
        ids = [slot.svt_id for slot in bp.slots]
        current = getattr(self.driver, "current_party_svt_ids", None)
        if current:
            ids = list(current())
        hint = (
            self.db.resolve_servant_id(event.servant_hint)
            if event.servant_hint
            else None
        )
        detected = getattr(self.driver, "detect_max_bond_slots", lambda: [])()
        if len(ids) != 6:
            return self._finish("unresolved_max_bond", True)
        if isinstance(detected, dict):
            for i, sid in detected.items():
                ids[i] = sid
        targets = list(dict.fromkeys(detected or []))
        if not targets and hint:
            targets = [
                i
                for i, sid in enumerate(ids)
                if sid == hint and bp.slots[i].role != "support"
            ]
        if not targets or any(
            i not in range(6) or bp.slots[i].role == "support" for i in targets
        ):
            return self._finish("unresolved_max_bond", True)
        if len(targets) == 1 and hint:
            i = targets[0]
            if ids[i] not in (None, hint):
                return self._finish("unresolved_max_bond", True)
            ids[i] = hint
        if any(ids[i] not in self.db.servants for i in targets):
            return self._finish("unresolved_max_bond", True)
        remaining = []
        for i in targets:
            sid = ids[i]
            record = self.db.servants[sid]
            rank = event.bond_level if len(targets) == 1 else None
            rank = rank or max(record.effective_bond_cap, record.effective_bond_rank)
            self.db.overlay.mark_max_bond(sid, rank)
            allowed, _ = can_use_dreamfire(sid, self.db, self.config)
            backline = any(
                e.svt_id == sid and e.allow_backline_bond
                for e in self.config.bond_policy.dreamfire_whitelist
            )
            if self._stop():
                return self._finish("stopped", True)
            if (
                allowed
                and rank >= record.effective_bond_cap
                and (bp.slots[i].role == "core" or backline)
            ):
                if self.driver.apply_dreamfire_or_continue(sid) is not False:
                    self.db.overlay.record_dreamfire_used(sid, rank + 1)
                    self.journal.log_event(
                        "dreamfire_used", svt_id=sid, new_cap=rank + 1
                    )
                    continue
            remaining.append(i)
        if not remaining:
            return self._resume("dreamfire_resumed")
        if all(bp.slots[i].role == "backline" for i in remaining):
            cost = getattr(self.driver, "ce_total_cost", lambda: 0)()
            plan = self.editor.plan_backline_swap(bp, remaining, ids, cost)
            if plan.can_swap_in_place:
                if not self.editor.apply_backline_swap(plan):
                    return self._finish("party_edit_failed", True)
                for i, _, new in plan.replacements:
                    bp.slots[i] = replace(
                        bp.slots[i], svt_id=new.svt_id, name=new.name, cost=new.cost
                    )
                return self._resume("backline_swapped_resumed")
        return self._switch()

    def _consult(self, reason):
        if self.budget is None:
            self.budget = IncidentBudget(
                self.config.codex.max_calls_per_incident, clock=self.clock
            )
        folder = self.config.runtime / "incidents" / str(time.time_ns())
        images = []
        capture = getattr(self.driver, "screenshot", None)
        if capture:
            frame = capture()
            if isinstance(frame, (str, Path)):
                images.append(Path(frame))
            elif hasattr(frame, "save"):
                folder.mkdir(parents=True, exist_ok=True)
                frame.save(folder / "screen.png")
                images.append(folder / "screen.png")
        try:
            decision = self.brain.decide(
                folder, reason, images, budget=self.budget, stop_fn=self._stop
            )
        except AllWorkspacesExhaustedError:
            return self._finish("all_workspaces_exhausted", True)
        except BudgetExceededError:
            return self._finish("budget_exceeded", True)
        except CodexBrainError:
            return self._finish("stopped" if self._stop() else "codex_error", True)
        # Advisory decisions cannot bypass transaction-specific safety gates.
        if decision.get("certain") is True:
            if decision["action"] == "switch_blueprint":
                return self._switch()
            if decision["action"] == "retry_network":
                return self._network()
            if decision["action"] in ("wait", "healthy") and reason == "battle_stall":
                return self._finish("observing_stall")
        return self._finish("needs_review", True)

    def _notice(self, event):
        kind = event.kind
        self.journal.log_event("notice", notice=kind)
        if kind in ("user_stopped", "ap_empty"):
            return self._finish(kind, True)
        if kind == "full_box":
            summary = self.clearer.clear_all_exp(self.state.active_pillar)
            if self._stop():
                return self._finish("stopped", True)
            if not summary.cleared_all or not summary.returned_to_pillar:
                return self._finish("incomplete_sale", True)
            return self._resume("cleared_box_resumed")
        if kind == "max_bond":
            return self._bond(event)
        if kind == "pillar_defeated":
            return self._advance()
        if kind == "count_done":
            if self.state.in_trial_mode and self.driver.battle_succeeded() is True:
                path = write_sanitized_profile(
                    self.source,
                    self.config,
                    profile_copy_name(self.source, self.config),
                    battle_mode="continuous",
                )
                self.bbc.load_profile(path)
                self.state.in_trial_mode = False
                self.state.blueprint.trial_required = False
                return self._resume("trial_promoted_continuous")
            return self._finish("count_done", True)
        return self._consult("Unknown BBC notice (untrusted): " + event.raw_text)

    def _network(self):
        if self.healer.handle_network_error():
            return self._finish("network_retried")
        return self._finish("network_failed", True)

    def _health(self):
        now = self.clock()
        info = getattr(self.driver, "screen_state", lambda: "running")()
        if isinstance(info, str):
            info = {"state": info}
        page = info["state"]
        limits = self.config.timeouts
        if page != "support_search":
            self.search_since = None
        if page not in ("battle", "battle_stall"):
            self.stall_since = self.budget = None
        if page == "network_error":
            return self._network()
        if page == "battle_wipe":
            spells = info.get("command_spells_available", 0)
            result = self.healer.handle_battle_wipe(
                self.state.consecutive_wipes, spells
            )
            self.state.consecutive_wipes += 1
            if result == "withdrawn_switch_comp":
                return self._switch()
            return self._finish(result, result == "stopped")
        if page == "battle_success":
            self.state.consecutive_wipes = 0
        if (
            self.trial_since is not None
            and now - self.trial_since >= limits.trial_battle_max_sec
        ):
            self.journal.log_event("trial_timeout", pillar=self.state.active_pillar)
            if self._stop():
                return self._finish("stopped", True)
            withdraw = getattr(self.driver, "withdraw_battle", None)
            if withdraw and withdraw() is False:
                return self._finish("trial_withdraw_failed", True)
            self.trial_since = None
            self.state.in_trial_mode = False
            return self._switch()
        if page == "support_search":
            if self.search_since is None:
                self.search_since = info.get("searching_since", now)
            if self.healer.check_support_timeout(self.search_since, now):
                if self.driver.abort_support_search() is False:
                    return self._finish("support_abort_failed", True)
                return self._switch()
        elif page in ("battle", "battle_stall"):
            if self.stall_since is None or info.get("progress"):
                self.stall_since = info.get("last_progress", now)
                self.budget = None
            if (
                page == "battle_stall"
                or now - self.stall_since > limits.battle_stall_max_sec
            ):
                return self._consult("battle_stall")
        elif page not in ("running", "battle_success"):
            return self._finish("unknown_screen", True)
        return self._finish("running")

    def step_once(self) -> str:
        if self._stop():
            return self._finish("stopped", True)
        if self.halted:
            return self.halted
        if not self.state.active_pillar:
            return self._finish("paused_no_comp", True)
        try:
            try:
                notice = self.bbc.read_and_dismiss_notice()
            except (RuntimeError, OSError):
                action = self.healer.recover_missing_process()
                if not action:
                    raise
                return self._finish(action, True)
            if notice:
                return self._notice(classify_notice(notice))
            action = self.healer.recover_missing_process()
            if action:
                return self._finish(action, True)
            return self._health()
        except Exception as exc:
            self.journal.log_event(
                "failure", error=type(exc).__name__, hook=getattr(exc, "name", None)
            )
            if isinstance(exc, AttributeError) and exc.obj is self.driver:
                return self._finish("driver_hook_unavailable", True)
            return self._finish("stopped" if self._stop() else "driver_error", True)

    def run_loop(self, max_ticks=None):
        ticks = 0
        result = None
        while max_ticks is None or ticks < max_ticks:
            result = self.step_once()
            ticks += 1
            if self.halted or ticks == max_ticks:
                break
            time.sleep(self.config.timeouts.poll_interval_sec)
        return result
