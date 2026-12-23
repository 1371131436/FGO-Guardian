"""Single raid party per pillar. Slot numbers follow BBC's zero-based convention."""

from dataclasses import dataclass
from pathlib import Path

from .box_db import BoxDB, ServantRecord, classify_bbc_slots, pick_backline_candidates
from .config import is_stop_requested, read_json, write_sanitized_profile


@dataclass
class SlotSpec:
    index: int
    role: str
    svt_id: int | None
    name: str | None
    ce_name: str | None = None
    cost: int = 0


@dataclass
class PartyBlueprint:
    name: str
    bbc_script: str
    slots: list[SlotSpec]
    master_equip_id: int | None = None
    reference_image: str | None = None
    trial_required: bool = False
    source: str = "preset"


@dataclass
class BacklineSwapPlan:
    can_swap_in_place: bool
    reason: str
    replacements: list[tuple[int, int | None, ServantRecord]]
    remaining_cost: int = 0


def blueprint_from_bbc_script(
    name: str,
    script_path: Path,
    box_db: BoxDB,
    *,
    reference_image=None,
    trial_required=False,
    source="preset",
) -> PartyBlueprint:
    script = read_json(script_path)
    slots = []
    for i, role in classify_bbc_slots(script).items():
        servant = script.get(f"servant_{i}_name")
        sid = box_db.resolve_servant_id(servant) if servant else None
        record = box_db.servants.get(sid)
        cost = record.cost if record and role != "support" else 0
        ce = script.get(f"ce_{i}_name") or script.get(f"equip_{i}_name")
        slots.append(SlotSpec(i, role, sid, servant, ce, cost))
    return PartyBlueprint(
        name,
        str(script_path),
        slots,
        script.get("master_equip"),
        reference_image,
        trial_required,
        source,
    )


def profile_copy_name(path, config):
    # Tier 3 sources already live under profiles. Keep them immutable on promotion.
    if Path(path).resolve().parent == (config.runtime / "profiles").resolve():
        return "run-" + Path(path).name
    return None


class SingleSlotPartyEditor:
    def __init__(self, config, box_db, bbc_ctl, driver, journal, brain=None):
        self.config, self.db, self.bbc = config, box_db, bbc_ctl
        self.driver, self.journal = driver, journal

    def plan_backline_swap(
        self,
        blueprint: PartyBlueprint,
        maxed_slots: list[int],
        current_party_svt_ids: list[int | None],
        ce_total_cost: int = 0,
    ) -> BacklineSwapPlan:
        targets = list(dict.fromkeys(maxed_slots))
        if not targets or any(
            i not in range(6) or blueprint.slots[i].role != "backline" for i in targets
        ):
            return BacklineSwapPlan(False, "core_slot_maxed", [])
        if (
            len(current_party_svt_ids) != 6
            or type(ce_total_cost) is not int
            or ce_total_cost < 0
        ):
            return BacklineSwapPlan(False, "unknown_cost", [])
        ids = [
            sid if sid is not None else slot.svt_id
            for sid, slot in zip(current_party_svt_ids, blueprint.slots)
        ]
        budget = self.db.cost_max - ce_total_cost
        for i, sid in enumerate(ids):
            slot = blueprint.slots[i]
            if slot.role == "support":
                continue
            record = self.db.servants.get(sid)
            if i in targets:
                if record:
                    self.db.overlay.mark_max_bond(
                        sid, max(record.effective_bond_rank, record.effective_bond_cap)
                    )
            elif record:
                budget -= record.cost
            elif sid is not None or slot.name:
                return BacklineSwapPlan(False, "unknown_cost", [])
        pool = pick_backline_candidates(
            self.db,
            self.config,
            {s for s in ids if s is not None},
            budget,
            limit=len(self.db.servants),
        )
        replacements = []
        for pos, i in enumerate(targets):
            left = len(targets) - pos - 1
            if len(pool) <= left:
                return BacklineSwapPlan(False, "insufficient_candidates", [])
            # A preferred candidate must leave room for the cheapest feasible suffix.
            costs = sorted(s.cost for s in pool)
            if sum(costs[: left + 1]) > budget:
                return BacklineSwapPlan(False, "insufficient_cost", [])
            reserve = sum(costs[:left])
            chosen = next(s for s in pool if s.cost + reserve <= budget)
            replacements.append((i, ids[i], chosen))
            pool.remove(chosen)
            budget -= chosen.cost
        return BacklineSwapPlan(True, "ok", replacements, budget)

    def apply_backline_swap(self, plan: BacklineSwapPlan) -> bool:
        if not plan.can_swap_in_place or not plan.replacements:
            return False
        for i, old, record in plan.replacements:
            if is_stop_requested(self.config) or self.driver.stop_requested():
                return False
            if self.driver.replace_party_slot(i, record, keep_ce=True) is False:
                return False
            self.journal.log_event("backline_swap", slot=i, old=old, new=record.svt_id)
        return True

    def apply_blueprint(
        self, pillar_name: str, blueprint: PartyBlueprint, src_script_path: Path
    ) -> Path:
        if is_stop_requested(self.config):
            raise RuntimeError("stopped")
        mode = "trial" if blueprint.trial_required else "continuous"
        path = write_sanitized_profile(
            src_script_path,
            self.config,
            profile_copy_name(src_script_path, self.config),
            battle_mode=mode,
        )
        if self.driver.apply_party_blueprint(pillar_name, blueprint) is False:
            raise RuntimeError("party edit failed")
        self.bbc.load_profile(path)
        self.bbc.set_battle_count(int(blueprint.trial_required))
        self.journal.log_event(
            "blueprint",
            pillar=pillar_name,
            name=blueprint.name,
            mode=mode,
            source=blueprint.source,
        )
        return path
