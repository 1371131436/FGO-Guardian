"""Offline Chaldea / BBC imports and account-aware farming party selection."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

from .box_db import (
    BoxDB,
    ServantRecord,
    can_use_dreamfire,
    classify_bbc_slots,
    pick_backline_candidates,
)
from .config import GuardianV2Config, _normalized, read_json

# BBC master_info SN -> game userEquip.equipId (also Chaldea mysticCode.id).
EQUIP_IDS = (
    100,
    40,
    160,
    50,
    150,
    170,
    20,
    1,
    110,
    30,
    120,
    70,
    60,
    130,
    80,
    90,
    190,
    210,
    240,
    260,
    330,
    340,
    360,
    410,
    430,
    440,
    460,
    470,
)
MASTER_SN = {game_id: sn for sn, game_id in enumerate(EQUIP_IDS)}
LOG = logging.getLogger(__name__)


@dataclass
class CompMember:
    slot: int
    svt_id: int | None = None
    name: str | None = None
    is_support: bool = False
    min_np: int = 1
    min_lv: int = 1
    min_skills: tuple[int, int, int] = (1, 1, 1)
    min_appends: dict[int, int] = field(default_factory=dict)
    ce_id: int | None = None
    ce_name: str | None = None
    ce_mlb: bool = False
    ce_cost: int = 12

    def __post_init__(self):
        if self.is_support:
            self.ce_cost = 0


@dataclass
class WaveAction:
    wave: int
    turn: int = 0
    skills: list = field(default_factory=list)
    nps: list[int] = field(default_factory=list)
    strategy: list | None = None


@dataclass
class ChaldeaComp:
    comp_id: str
    title: str
    pillar_tags: list[str]
    turns: int
    master_equip_id: int
    assist_idx: int
    members: list[CompMember]
    waves: list[WaveAction]
    source: str = "chaldea_json"
    import_errors: list[str] = field(default_factory=list)


@dataclass
class MatchResult:
    comp: ChaldeaComp
    feasible: bool
    score: float
    reasons: list[str]
    core_cost: int
    remaining_cost: int
    backline_fill: list[tuple[int, ServantRecord]]


class ChaldeaCatalog:
    def __init__(self, chaldea_dir=None, box_db=None):
        self.servants = {}
        self.ces = {}
        self.mystics = dict(MASTER_SN)
        if box_db:
            for sn, row in box_db.master_info.items():
                self.mystics[_normalized(row["name"])] = sn
        if not chaldea_dir:
            return
        game = Path(chaldea_dir)
        if game.name != "game":
            game = game / "userdata/game"
        for kind in ("servants", "craftEssences", "mysticCodes"):
            for path in sorted(game.glob(kind + ".*json")):
                try:
                    rows = read_json(path)
                    for row in rows.values() if isinstance(rows, dict) else rows:
                        sid = int(row["id"])
                        if kind == "mysticCodes":
                            if sid in MASTER_SN:
                                for key in ("name", "shortName"):
                                    if row.get(key):
                                        self.mystics[_normalized(row[key])] = MASTER_SN[
                                            sid
                                        ]
                            continue
                        no = int(row["collectionNo"])
                        if kind == "servants":
                            self.servants[no] = sid
                            self.servants[_normalized(row["name"])] = sid
                        else:
                            info = (sid, row["name"], int(row["cost"]))
                            for key in (sid, no, _normalized(row["name"])):
                                self.ces[key] = info
                except (OSError, ValueError, TypeError, KeyError):
                    LOG.warning("Invalid catalog file %s", path)


def _first(row, *keys, default=None):
    return next((row[k] for k in keys if row.get(k) is not None), default)


def _key(value):
    return int(value) if str(value).isdecimal() else _normalized(str(value))


def _member(row, index, db, catalog, assist):
    slot = int(row.get("slot", index))
    svt = row.get("svt") or {}
    if not isinstance(svt, dict):
        svt = {"svtId": svt}
    data = {**svt, **row}
    name = data.get("name")
    sid = _first(data, "svt_id", "svtId", "id")
    if sid:
        sid = int(sid)
        if name and db.resolve_servant_id(name) not in (None, sid):
            raise ValueError("inconsistent servant identity")
    elif data.get("collectionNo"):
        no = int(data["collectionNo"])
        sid = catalog.servants.get(no)
        if not sid:
            name = f"collectionNo:{no}"
    elif name:
        sid = db.resolve_servant_id(name) or catalog.servants.get(_normalized(name))
    if sid in db.servant_info:
        name = db.servant_info[sid]["name"]
    skills = _first(
        row, "min_skills", "skillLvs", "skillLevels", "skills", default=[1] * 3
    )
    appends = _first(
        row, "min_appends", "appendLvs", "appendSkillLvs", "appendSkills", default={}
    )
    levels = appends.items() if isinstance(appends, dict) else enumerate(appends, 1)
    requirements = {
        int(i) - 99 if int(i) >= 100 else int(i): int(v)
        for i, v in levels
        if v and int(v) > 0
    }
    ce = _first(row, "ce", "craftEssence", default={}) or {}
    if not isinstance(ce, dict):
        ce = {"id": ce} if str(ce).isdecimal() else {"name": ce}
    ce_id = _first(row, "ce_id", "ceId", default=ce.get("id"))
    ce_name = _first(row, "ce_name", "ceName", default=ce.get("name"))
    ref = ce_id or ce.get("collectionNo") or ce_name
    info = catalog.ces.get(_key(ref)) if ref else None
    if info:
        ce_id, official, cost = info
        ce_name = ce_name or official
    else:
        cost = int(row.get("ce_cost", ce.get("cost", 12)))
        if ce.get("collectionNo") and not ce_id:
            raise ValueError("unresolved CE collectionNo")
    return CompMember(
        slot,
        sid or None,
        name,
        bool(_first(row, "is_support", "isSupport", "support", default=slot == assist)),
        int(_first(row, "min_np", "npLv", "npLevel", "np", default=1)),
        int(_first(row, "min_lv", "lv", "level", default=1)),
        tuple(map(int, skills)),
        requirements,
        int(ce_id) if ce_id else None,
        ce_name,
        bool(
            _first(
                row,
                "ce_mlb",
                "ceMlb",
                default=_first(ce, "mlb", "limitBreak", default=False),
            )
        ),
        cost,
    )


def _skill(action):
    if not isinstance(action, dict):
        return action
    kind = action.get("type", "skill")
    if kind in ("orderChange", "order_change", "swap") or "back" in action:
        return [
            12,
            int(_first(action, "front", "from")),
            int(_first(action, "back", "to")),
        ]
    number = int(_first(action, "skill", "skillNum", "skill_num", "num", "index"))
    if kind in ("masterSkill", "master"):
        number += 9
    elif "slot" in action:
        number += int(action["slot"]) * 3
    elif "servant" in action:
        number += (int(action["servant"]) - 1) * 3
    return (
        [number, int(action["target"])] if action.get("target") is not None else number
    )


def _waves(data):
    grouped = {}
    for i, row in enumerate(_first(data, "waves", "actions", default=[])):
        # Group flat actions by wave/turn. BBC skill targets and swap positions are 1-based.
        wave = int(row.get("wave", i + 1 if "waves" in data else 1))
        turn = int(row.get("turn", 0))
        out = grouped.setdefault((wave, turn), WaveAction(wave, turn))
        if row.get("strategy") is not None:
            out.strategy = row["strategy"]
        actions = row.get("actions", row.get("skills", []))
        if "type" in row or "skill" in row:
            actions = [row]
        for action in actions:
            if isinstance(action, dict) and action.get("type") in (
                "np",
                "NP",
                "treasureDevice",
            ):
                out.nps.append(int(_first(action, "slot", "servant", "np", "index")))
            else:
                out.skills.append(_skill(action))
        if row.get("orderChange"):
            swap = row["orderChange"]
            if isinstance(swap, dict):
                out.skills.append(_skill(dict(swap, type="orderChange")))
            else:
                front, back = swap
                out.skills.append([12, int(front), int(back)])
        if row.get("type") not in ("np", "NP", "treasureDevice"):
            nps = _first(row, "nps", "np", default=[])
            out.nps.extend(map(int, nps if isinstance(nps, list) else [nps]))
    return list(grouped.values())


def parse_chaldea_comp_dict(
    data: dict, box_db: BoxDB, catalog=None, *, source="chaldea_json"
) -> ChaldeaComp:
    catalog = catalog or ChaldeaCatalog(box_db=box_db)
    if isinstance(data.get("data"), dict):
        data = {**data, **data["data"]}
    if isinstance(data.get("team"), dict):
        data = {**data, **data["team"]}
    assist = _first(data, "assist_idx", "assistIdx", "supportIdx")
    if assist is not None:
        assist = int(assist)
    members = [
        _member(r, i, box_db, catalog, assist)
        for i, r in enumerate(_first(data, "members", "svts", default=[]))
        if r
    ]
    if assist is None:
        assist = next((m.slot for m in members if m.is_support), -1)
    master = _first(data, "master_equip_id", "master_equip")
    if master is not None and not str(master).lstrip("-").isdecimal():
        master = catalog.mystics.get(_key(master), -1)
    if master is None:
        mystic = data.get("mysticCode")
        if isinstance(mystic, dict):
            mystic = _first(mystic, "id", "name")
        master = catalog.mystics.get(_key(mystic), -1)
    waves = _waves(data)
    tags = _first(data, "pillar_tags", "pillarTags", default=[])
    identity = _first(data, "comp_id", "id", "uuid")
    if identity is None:
        identity = hashlib.sha256(
            json.dumps(data, sort_keys=True).encode()
        ).hexdigest()[:16]
    if not all(isinstance(tag, str) and tag.strip() for tag in tags):
        raise ValueError("invalid tags")
    return ChaldeaComp(
        str(identity),
        str(data.get("title") or data.get("name") or identity),
        [tags] if isinstance(tags, str) else list(tags),
        int(data.get("turns", len(waves))),
        int(master),
        int(assist),
        members,
        waves,
        source,
        list(data.get("import_errors", [])),
    )


def comp_from_bbc_script(
    script_path: Path, box_db: BoxDB, *, pillar_tags=None
) -> ChaldeaComp:
    path = Path(script_path)
    script = read_json(path)
    assist = int(script["assistIdx"])
    members = []
    for i, role in classify_bbc_slots(script).items():
        if role == "backline":
            continue
        name = script.get(f"servant_{i}_name")
        m = CompMember(i, box_db.resolve_servant_id(name), name, role == "support")
        if m.is_support:
            m.ce_name = (script.get("assistEquip") or [None])[0]
            m.ce_mlb = bool(script.get("fullEquip"))
            m.min_np = int(script.get("NPlevel", 1))
            m.min_lv = int(script.get("servantLevel", 1))
            levels = script.get("skillsLevel") or [1] * 3
            m.min_skills = tuple(map(int, levels[:3]))
            m.min_appends = {j: int(v) for j, v in enumerate(levels[3:], 1) if v}
        else:
            m.ce_name = script.get(f"ce_{i}_name") or script.get(f"equip_{i}_name")
            m.ce_id = script.get(f"ce_{i}_id")
            m.ce_cost = int(script.get(f"ce_{i}_cost", 12))
            m.ce_mlb = bool(script.get(f"ce_{i}_mlb"))
        members.append(m)
    waves = []
    errors = []
    for w in range(1, 4):
        turns = int(script.get(f"round{w}_turns", 0))
        if turns not in range(4):
            errors.append(f"unsupported_turn_count:{w}")
            continue
        if script.get(f"round{w}_extraSkill") or script.get(f"round{w}_extraStrategy"):
            errors.append(f"unsupported_extra_actions:{w}")
        for t in range(turns):
            prefix = f"round{w}_turn{t}_"
            if script.get(prefix + "condition"):
                errors.append(f"unsupported_condition:{w}:{t}")
            action = WaveAction(
                w,
                t,
                script.get(prefix + "skill") or [],
                script.get(prefix + "np") or [],
                script.get(prefix + "strategy"),
            )
            if not isinstance(action.skills, list) or not isinstance(action.nps, list):
                errors.append(f"invalid_action:{w}:{t}")
            elif action.skills or action.nps or action.strategy:
                waves.append(action)
    return ChaldeaComp(
        "bbc-" + path.stem,
        path.stem,
        list(pillar_tags or []),
        len(waves),
        int(script.get("master_equip", -1)),
        assist,
        members,
        waves,
        "bbc_library",
        errors,
    )


IMPORT_ERRORS = (OSError, TypeError, KeyError, ValueError, AttributeError, IndexError)


def _parse_rows(rows, db, catalog, source):
    result = []
    for row in rows.values() if isinstance(rows, dict) else rows:
        if not isinstance(row, dict):
            continue
        try:
            result.append(parse_chaldea_comp_dict(row, db, catalog, source=source))
        except IMPORT_ERRORS as exc:
            LOG.warning("Skipping invalid %s team (%s)", source, type(exc).__name__)
    return result


def load_chaldea_userdata_comps(userdata_path: Path, box_db: BoxDB, catalog=None):
    try:
        data = read_json(userdata_path)
        users = data.get("users", [data])
        current = data.get("curUserKey", data.get("cur", 0))
        if isinstance(users, dict):
            user = users[str(current)]
        else:
            user = next((u for u in users if str(u.get("id")) == str(current)), None)
            if user is None:
                user = users[0 if len(users) == 1 else int(current)]
        sim = user["battleSim"]
        return [
            comp
            for key in ("teams", "favoriteTeams")
            for comp in _parse_rows(
                sim.get(key) or [], box_db, catalog, "chaldea_userdata"
            )
        ]
    except IMPORT_ERRORS:
        return []


def load_comps_from_dir(comps_dir: Path, box_db: BoxDB, catalog=None):
    path = Path(comps_dir)
    result = []
    for file in [path] if path.is_file() else sorted(path.glob("*.json")):
        try:
            data = read_json(file)
            if isinstance(data, dict):
                if "users" in data or "battleSim" in data:
                    result.extend(load_chaldea_userdata_comps(file, box_db, catalog))
                    continue
                if "assistIdx" in data and "usedServant" in data:
                    result.append(comp_from_bbc_script(file, box_db))
                    continue
                data = data.get("teams", data.get("comps", [data]))
            result.extend(_parse_rows(data, box_db, catalog, "chaldea_json"))
        except IMPORT_ERRORS as exc:
            LOG.warning("Skipping %s (%s)", file.name, type(exc).__name__)
    return result


def extract_share_id(url_or_id: str) -> str | None:
    value = url_or_id.strip()
    if re.fullmatch("[0-9]+", value):
        return value
    try:
        parsed = urlparse(value)
        if (
            parsed.scheme == "https"
            and parsed.netloc in ("chaldea.center", "link.chaldea.center")
            and parsed.path.rstrip("/") == "/laplace/share"
        ):
            ids = parse_qs(parsed.query).get("id", [])
            if len(ids) == 1 and re.fullmatch("[0-9]+", ids[0]):
                return ids[0]
    except ValueError:
        pass
    return None


def fetch_chaldea_share(url_or_id: str, *, fetcher=None) -> dict | None:
    share_id = extract_share_id(url_or_id)
    if not share_id:
        return None
    try:
        if fetcher:
            data = fetcher(share_id)
        else:
            with urlopen(
                f"https://chaldea.center/laplace/share?id={share_id}", timeout=4
            ) as response:
                data = response.read(4_000_000)
        if isinstance(data, (bytes, str)):
            data = json.loads(data)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _valid_skill(skill, occupied):
    if type(skill) is int:
        return 1 <= skill <= 12
    if not isinstance(skill, list) or not all(type(x) is int for x in skill):
        return False
    if len(skill) == 2:
        return 1 <= skill[0] <= 12 and 1 <= skill[1] <= 3
    return (
        len(skill) == 3
        and skill[0] == 12
        and 1 <= skill[1] <= 3
        and 4 <= skill[2] <= 6
        and skill[2] - 1 in occupied
    )


def _fill(slots, db, config, excluded, budget):
    pool = [
        r
        for r in pick_backline_candidates(
            db, config, excluded, budget, limit=len(db.servants)
        )
        if r.effective_bond_rank <= 10
    ]
    result = []
    # Fill as many optional slots as possible, reserving the cheapest feasible suffix.
    costs = sorted(r.cost for r in pool)
    count = min(len(slots), len(pool))
    while count and sum(costs[:count]) > budget:
        count -= 1
    for i in slots[:count]:
        count -= 1
        reserve = sum(sorted(r.cost for r in pool)[:count])
        chosen = next(r for r in pool if r.cost + reserve <= budget)
        result.append((i, chosen))
        budget -= chosen.cost
        pool.remove(chosen)
    return result


def match_comp_to_box(
    comp: ChaldeaComp, box_db: BoxDB, config: GuardianV2Config
) -> MatchResult:
    db = box_db
    reasons = list(comp.import_errors)
    cost = maxed = 0
    occupied, owned, excluded = set(), set(), set()
    copies, mlbs = Counter(), Counter()
    sn = comp.master_equip_id
    if (
        sn not in range(len(EQUIP_IDS))
        or (db.master_info and sn not in db.master_info)
        or EQUIP_IDS[sn] not in db.equips
    ):
        reasons.append(f"missing_mystic_code:{sn}")
    if [m.slot for m in comp.members if m.is_support] != [comp.assist_idx]:
        reasons.append("invalid_support")
    for m in comp.members:
        if (
            not m.is_support
            and not m.svt_id
            and not m.name
            and m.slot in range(3, 6)
            and not (m.ce_id or m.ce_name)
        ):
            continue
        if m.slot not in range(6) or m.slot in occupied:
            reasons.append(f"invalid_slot:{m.slot}")
        occupied.add(m.slot)
        sid = m.svt_id or db.resolve_servant_id(m.name)
        if sid is not None:
            excluded.add(sid)
        if (
            len(m.min_skills) != 3
            or any(
                i not in range(1, 6) or not 1 <= v <= 10
                for i, v in m.min_appends.items()
            )
            or any(not 0 <= v <= 10 for v in m.min_skills)
            or not 0 <= m.min_np <= 5
            or not 0 <= m.min_lv <= 120
            or m.ce_cost < 0
        ):
            reasons.append(f"invalid_requirements:{m.slot}")
        if m.name and sid and db.resolve_servant_id(m.name) not in (None, sid):
            reasons.append(f"servant_name_mismatch:{m.slot}")
        if sid not in db.servant_info:
            reasons.append(f"unknown_servant:{m.name or sid}")
            continue
        if m.is_support:
            if m.ce_id and not m.ce_name:
                reasons.append("unknown_support_ce")
            continue
        if sid in owned:
            reasons.append(f"duplicate_servant:{sid}")
        owned.add(sid)
        record = db.servants.get(sid)
        if not record or record.in_storage:
            reasons.append(f"not_owned:{sid}")
            continue
        name = record.name
        cost += record.cost
        lv, np_lv, skills = db.active_levels.get(
            sid, (record.lv, record.np_lv, record.skill_lvs)
        )
        if lv < m.min_lv:
            reasons.append(f"insufficient_lv:{name}")
        if np_lv < m.min_np:
            reasons.append(f"insufficient_np:{name}")
        for i, (actual, req) in enumerate(zip(skills, m.min_skills), 1):
            if actual < req:
                reasons.append(f"insufficient_skill_{i}:{name}")
        for i, req in m.min_appends.items():
            if record.append_lvs.get(i, 0) < req:
                reasons.append(f"insufficient_append_{i}:{name}")
        if record.effective_bond_rank >= record.effective_bond_cap:
            maxed += 1
            if not can_use_dreamfire(sid, db, config)[0]:
                reasons.append(f"max_bond_no_dreamfire:{name}")
        if m.ce_id or m.ce_name or m.ce_mlb:
            cost += m.ce_cost
            copies[m.ce_id] += 1
            mlbs[m.ce_id] += int(m.ce_mlb)
            ce = db.craft_essences.get(m.ce_id)
            if not ce or copies[m.ce_id] > max(1, ce.count):
                reasons.append(f"missing_ce:{m.ce_id or m.ce_name}")
            elif m.ce_mlb and (not ce.mlb or mlbs[m.ce_id] > max(1, ce.mlb_count)):
                reasons.append(f"missing_mlb:{m.ce_id}")
    if not {0, 1, 2} <= occupied:
        reasons.append("incomplete_frontline")
    if (
        not 1 <= comp.turns <= 3
        or not 1 <= len(comp.waves) <= 3
        or not any(a.skills or a.nps or a.strategy for a in comp.waves)
    ):
        reasons.append("invalid_turns")
    seen = set()
    for action in comp.waves:
        key = action.wave, action.turn
        if (
            action.wave not in (1, 2, 3)
            or action.turn not in range(3)
            or key in seen
            or not all(_valid_skill(s, occupied) for s in action.skills)
            or len(action.nps) > 3
            or not all(type(i) is int and 1 <= i <= 3 for i in action.nps)
            or (action.strategy is not None and not isinstance(action.strategy, list))
        ):
            reasons.append(f"invalid_action:{key}")
        seen.add(key)
    remaining = db.cost_max - cost
    if remaining < 0:
        reasons.append(f"cost_overflow:{cost}")
    fill = (
        []
        if reasons
        else _fill(sorted(set(range(3, 6)) - occupied), db, config, excluded, remaining)
    )
    score = (
        (4 - comp.turns) * 100
        + (0 if maxed else 20)
        + len(fill) * 5
        + (comp.source != "bbc_library")
    )
    return MatchResult(comp, not reasons, float(score), reasons, cost, remaining, fill)


def rank_comps_for_pillar(pillar_name, comps, box_db, config, *, exclude_comp_ids=None):
    pillar = pillar_name.casefold()
    results = []
    for comp in comps:
        if exclude_comp_ids and comp.comp_id in exclude_comp_ids:
            continue
        tags = [tag.casefold() for tag in comp.pillar_tags]
        if pillar and tags and not any(tag in pillar for tag in tags):
            continue
        match = match_comp_to_box(comp, box_db, config)
        if match.feasible:
            if pillar in tags:
                match.score += 50
            results.append(match)
    return sorted(results, key=lambda r: -r.score)
