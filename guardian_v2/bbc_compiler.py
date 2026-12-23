"""Compile validated teams into local BBC profiles. Never start BBC here."""

import re
from pathlib import Path

from .box_db import BoxDB, classify_bbc_slots
from .chaldea_bridge import (
    ChaldeaComp,
    MatchResult,
    match_comp_to_box,
    rank_comps_for_pillar,
)
from .config import (
    ROOT,
    GuardianV2Config,
    atomic_json,
    enforce_bbc_redlines,
    original_bbc_dir,
)
from .engine import Tier3Provider
from .party_editor import PartyBlueprint, SlotSpec


def compile_comp_to_bbc(
    comp: ChaldeaComp, box_db: BoxDB, config: GuardianV2Config, *, battle_mode="trial"
) -> dict:
    match = match_comp_to_box(comp, box_db, config)
    if not match.feasible:
        raise ValueError(", ".join(match.reasons))
    if battle_mode not in ("trial", "continuous"):
        raise ValueError("battle_mode")
    support = next(m for m in comp.members if m.is_support)
    active = [m for m in comp.members if m.svt_id or m.name]
    raw = dict(
        assistIdx=comp.assist_idx,
        assistEquip=[support.ce_name, None, None],
        usedServant=sorted({m.slot for m in active}),
        fullEquip=int(support.ce_mlb),
        NPlevel=support.min_np,
        servantLevel=support.min_lv,
        skillsLevel=[
            *support.min_skills,
            *[support.min_appends.get(i, 0) for i in range(1, 6)],
        ],
        master_equip=comp.master_equip_id,
        server="CH",
        connectMode="MuMuApi",
        allNotSkip=1,
        noGrandRefresh=1,
        assistMode="从者礼装",
        assistTags=[],
    )
    for i in range(6):
        raw[f"servant_{i}_name"] = None
    for m in active:
        sid = m.svt_id or box_db.resolve_servant_id(m.name)
        raw[f"servant_{m.slot}_name"] = box_db.servant_info[sid]["name"]
        if not m.is_support and m.ce_id:
            for key in ("id", "name", "cost", "mlb"):
                raw[f"ce_{m.slot}_{key}"] = getattr(m, "ce_" + key)
    actions = {(a.wave, a.turn): a for a in comp.waves}
    for w in range(1, 4):
        turns = 1 + max((t for wave, t in actions if wave == w), default=0)
        raw[f"round{w}_turns"] = turns
        raw[f"round{w}_extraSkill"] = []
        raw[f"round{w}_extraStrategy"] = None
        for t in range(turns):
            action = actions.get((w, t))
            prefix = f"round{w}_turn{t}_"
            raw[prefix + "skill"] = action.skills if action else []
            raw[prefix + "np"] = action.nps if action else []
            raw[prefix + "strategy"] = action.strategy if action else None
            raw[prefix + "condition"] = None
    compiled = enforce_bbc_redlines(raw, config, battle_mode=battle_mode)
    roles = classify_bbc_slots(compiled)
    if any(roles[m.slot] != ("support" if m.is_support else "core") for m in active):
        raise ValueError("BBC role mismatch")
    return compiled


def write_compiled_comp(
    match: MatchResult,
    box_db: BoxDB,
    config: GuardianV2Config,
    *,
    pillar_name: str,
    battle_mode="trial",
) -> tuple[PartyBlueprint, Path]:
    if not match.feasible:
        raise ValueError("infeasible match")
    comp = match.comp
    script = compile_comp_to_bbc(comp, box_db, config, battle_mode=battle_mode)
    safe_id = re.sub(r"[^\w-]+", "_", comp.comp_id)[:100]
    path = config.runtime / "profiles" / f"tier3-{safe_id}.json"
    if any(
        path.resolve().is_relative_to(root.resolve())
        for root in (original_bbc_dir(config), ROOT / config.chaldea_dir)
    ):
        raise ValueError("protected directory")
    members = {m.slot: m for m in comp.members}
    fill = dict(match.backline_fill)
    slots = []
    for i, role in classify_bbc_slots(script).items():
        if role == "backline":
            r = fill.get(i)
            slot = SlotSpec(
                i,
                role,
                r.svt_id if r else None,
                r.name if r else None,
                cost=r.cost if r else 0,
            )
        else:
            m = members[i]
            sid = m.svt_id or box_db.resolve_servant_id(m.name)
            slot = SlotSpec(
                i,
                role,
                sid,
                script[f"servant_{i}_name"],
                m.ce_name,
                0 if m.is_support else box_db.servants[sid].cost,
            )
        slots.append(slot)
    bp = PartyBlueprint(
        comp.title or pillar_name,
        str(path),
        slots,
        comp.master_equip_id,
        trial_required=battle_mode == "trial",
        source="tier3",
    )
    atomic_json(path, script)
    return bp, path


def make_tier3_provider(
    comps_loader, box_db: BoxDB, config: GuardianV2Config
) -> Tier3Provider:
    tried_by_pillar = {}

    def provide(pillar_name, db=box_db, cfg=config):
        tried = tried_by_pillar.setdefault(pillar_name, set())
        ranked = rank_comps_for_pillar(
            pillar_name, comps_loader(pillar_name), db, cfg, exclude_comp_ids=tried
        )
        for match in ranked:
            if match.comp.comp_id in tried:
                continue
            tried.add(match.comp.comp_id)
            try:
                return write_compiled_comp(match, db, cfg, pillar_name=pillar_name)
            except ValueError:
                # Reject a malformed profile without retrying it on the next tick.
                continue
        return None

    return provide
