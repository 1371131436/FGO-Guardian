"""Read-only account snapshot with a separate, monotonic runtime bond overlay."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import DREAMFIRE, EXCLUDED, ROOT, _normalized, atomic_json, read_json

COST = {5: 16, 4: 12, 3: 7, 2: 4, 1: 3, 0: 4}


class BondOverlay:
    def __init__(self, path=None):
        self.path = Path(path) if path else ROOT / "runtime/v2/bond_overlay.json"
        self.data = read_json(self.path) if self.path.exists() else {}

    def get(self, svt_id):
        return self.data.get(str(svt_id), {})

    def _record(self, svt_id, key, level):
        if type(level) is not int or not 10 <= level <= 15:
            raise ValueError("invalid bond level")
        row = self.get(svt_id).copy()
        row[key] = max(level, row.get(key, 0))
        updated = {**self.data, str(int(svt_id)): row}
        atomic_json(self.path, updated)
        self.data = updated

    def mark_max_bond(self, svt_id, rank):
        self._record(svt_id, "rank", rank)

    def record_dreamfire_used(self, svt_id, new_cap):
        if new_cap <= 10:
            raise ValueError("invalid Dreamfire cap")
        self._record(svt_id, "cap", new_cap)


@dataclass
class ServantRecord:
    svt_id: int
    name: str
    star: int
    overlay: BondOverlay = field(repr=False)
    lv: int = 0
    np_lv: int = 0
    copy_count: int = 0
    in_storage: bool = True
    bond_points: int = 0
    bond_rank: int = 0
    bond_cap: int = 10
    is_grand: bool = False
    skill_lvs: tuple[int, int, int] = (1, 1, 1)
    append_lvs: dict[int, int] = field(default_factory=dict)

    @property
    def cost(self):
        return 0 if self.svt_id == 800100 else COST[self.star]

    @property
    def effective_bond_rank(self):
        return max(self.bond_rank, self.overlay.get(self.svt_id).get("rank", 0))

    @property
    def effective_bond_cap(self):
        return min(15, max(self.bond_cap, self.overlay.get(self.svt_id).get("cap", 0)))


@dataclass
class CraftEssence:
    svt_id: int
    max_limit_count: int = 0
    max_lv: int = 0
    count: int = 0
    mlb_count: int = 0

    @property
    def mlb(self):
        return self.max_limit_count >= 4


class BoxDB:
    def __init__(self, overlay):
        self.overlay = overlay
        self.servants = {}
        # Summary includes storage. Keep the best usable copy for active-party checks.
        self.active_levels = {}
        self.craft_essences = {}
        self.servant_info = {}
        self.names = {}
        self.aliases = {}
        self.master_info = {}
        self.equips = {}

    @classmethod
    def from_files(
        cls, account_path, servant_info_path, master_info_path=None, overlay_path=None
    ):
        db = cls(BondOverlay(overlay_path))
        raw = read_json(account_path)
        account = raw.get("cache", {}).get("replaced", raw)
        game = account["userGame"][0]
        db.cost_max, db.act_max, db.master_lv = (
            int(game[key]) for key in ("costMax", "actMax", "lv")
        )
        if master_info_path:
            db.master_info = {
                int(row["SN"]): dict(row, name=name)
                for name, row in read_json(master_info_path).items()
            }
        db.equips = {
            int(r["equipId"]): int(r["lv"]) for r in account.get("userEquip", [])
        }
        for name, meta in read_json(servant_info_path).items():
            sid = int(meta["SN"])
            db.servant_info[sid] = dict(meta, name=name)
            db.names[_normalized(name)] = sid
            aliases = meta.get("other_name") or []
            for alias in ([aliases] if isinstance(aliases, str) else aliases):
                key = _normalized(alias)
                if key and db.aliases.setdefault(key, sid) != sid:
                    db.aliases[key] = None  # ambiguous nickname
        for sid, _, alias in DREAMFIRE + EXCLUDED:
            if sid in db.servant_info:
                db.aliases[_normalized(alias)] = sid

        appends = {}
        for row in account.get("userSvtAppendPassiveSkillLv", []):
            levels = appends.setdefault(int(row["userSvtId"]), {})
            for num, level in zip(
                row["appendPassiveSkillNums"], row["appendPassiveSkillLvs"]
            ):
                slot = int(num) - 99
                if 1 <= slot <= 5 and 1 <= int(level) <= 10:
                    levels[slot] = max(levels.get(slot, 0), int(level))

        bonds = {int(r["svtId"]): r for r in account.get("userSvtCollection", [])}
        grand = {int(r["svtId"]) for r in account.get("userSvtGrand", [])}
        for section in ("userSvt", "userSvtStorage"):
            for row in account.get(section, []):
                sid, lv = int(row["svtId"]), int(row.get("lv", 0))
                if sid >= 9300000:
                    ce = db.craft_essences.setdefault(sid, CraftEssence(sid))
                    ce.count += 1
                    ce.mlb_count += int(int(row.get("limitCount", 0)) >= 4)
                    ce.max_lv = max(ce.max_lv, lv)
                    ce.max_limit_count = max(
                        ce.max_limit_count, int(row.get("limitCount", 0))
                    )
                    continue
                if sid >= 9000000 or sid not in db.servant_info:
                    continue
                if sid not in db.servants:
                    meta = db.servant_info[sid]
                    bond = bonds.get(sid, {})
                    db.servants[sid] = ServantRecord(
                        sid,
                        meta["name"],
                        int(meta["star"]),
                        db.overlay,
                        bond_points=int(bond.get("friendship", 0)),
                        bond_rank=int(bond.get("friendshipRank", 0)),
                        bond_cap=min(
                            15, 10 + int(bond.get("friendshipExceedCount", 0))
                        ),
                        is_grand=sid in grand,
                    )
                record = db.servants[sid]
                record.copy_count += 1
                record.in_storage &= section == "userSvtStorage"
                skills = tuple(int(row.get(f"skillLv{i}", 1)) for i in range(1, 4))
                np_lv = int(row.get("treasureDeviceLv1", 0))
                if section == "userSvt":
                    best = db.active_levels.get(sid)
                    if best is None or (lv, np_lv, sum(skills)) > (
                        best[0],
                        best[1],
                        sum(best[2]),
                    ):
                        db.active_levels[sid] = (lv, np_lv, skills)
                if (lv, np_lv, sum(skills)) > (
                    record.lv,
                    record.np_lv,
                    sum(record.skill_lvs),
                ):
                    record.lv, record.np_lv, record.skill_lvs = lv, np_lv, skills
                for slot, level in appends.get(int(row.get("id", -1)), {}).items():
                    record.append_lvs[slot] = max(record.append_lvs.get(slot, 0), level)
        db.active_levels = {
            sid: levels
            for sid, levels in db.active_levels.items()
            if levels
            != (db.servants[sid].lv, db.servants[sid].np_lv, db.servants[sid].skill_lvs)
        }
        return db

    def resolve_servant_id(self, value):
        if str(value).strip().isdecimal():
            return int(value) if int(value) in self.servant_info else None
        key = _normalized(str(value))
        return self.names.get(key, self.aliases.get(key))


def classify_bbc_slots(script_dict: dict) -> dict[int, str]:
    used = set(script_dict.get("usedServant", []))
    for key, skills in script_dict.items():
        if re.fullmatch(r"round\d+_turn\d+_skill", key):
            for skill in skills:
                if isinstance(skill, list) and len(skill) == 3 and skill[0] == 12:
                    used.add(skill[2] - 1)
    slots = {}
    for i in range(6):
        if i == script_dict.get("assistIdx"):
            slots[i] = "support"
        elif i in used or script_dict.get(f"servant_{i}_name"):
            slots[i] = "core"
        else:
            slots[i] = "backline"
    return slots


def can_use_dreamfire(svt_id_or_name, box_db, config) -> tuple[bool, str]:
    sid = box_db.resolve_servant_id(svt_id_or_name)
    if sid not in {e.svt_id for e in config.bond_policy.dreamfire_whitelist}:
        return False, "not whitelisted"
    record = box_db.servants.get(sid)
    if record is None:
        return False, "not owned"
    if record.effective_bond_rank >= 15:
        return False, "bond 15"
    if record.effective_bond_rank < 10:
        return False, "below bond 10"
    return True, "whitelisted"


def pick_backline_candidates(
    box_db, config, exclude_svt_ids, max_cost, limit=10
) -> list[ServantRecord]:
    policy = config.bond_policy
    excluded = {int(s) for s in exclude_svt_ids}
    excluded.update(e.svt_id for e in policy.backline_exclude)
    excluded.update(
        e.svt_id for e in policy.dreamfire_whitelist if not e.allow_backline_bond
    )
    candidates = [
        s
        for s in box_db.servants.values()
        if s.svt_id not in excluded
        and not s.in_storage
        and s.cost <= max_cost
        and s.effective_bond_rank < s.effective_bond_cap
    ]
    return sorted(
        candidates,
        key=lambda s: (
            s.effective_bond_rank > policy.backline_prefer_max_bond,
            s.effective_bond_rank,
            s.bond_points,
            -s.star,
            s.svt_id,
        ),
    )[: max(0, limit)]
