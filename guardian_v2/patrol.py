"""Read-only checks for startup and the external 45–60 minute patrol."""

import time
from dataclasses import asdict
from pathlib import Path

from .box_db import BoxDB, pick_backline_candidates
from .chaldea_bridge import match_comp_to_box, rank_comps_for_pillar
from .codex_brain import (
    CodexBrainError,
    CodexQuotaSwitcher,
    WorkspacePool,
    format_login_command,
)
from .config import resolve_quota_helper_path
from .config import is_stop_requested, ROOT, DEFAULT_PATH, load_config, original_bbc_dir
from .events import RuntimeJournal
from .party_editor import blueprint_from_bbc_script

LAB = ROOT / "runtime/bbc-lab"


def load_box(config):
    def local(path):
        path = ROOT / path
        original = original_bbc_dir(config)
        if path.is_relative_to(original):
            candidate = LAB / path.relative_to(original)
            if candidate.exists():
                return candidate
        return path

    return BoxDB.from_files(
        local(config.account_dump_path),
        local(config.servant_info_path),
        local(config.master_info_path),
        config.runtime / "bond_overlay.json",
    )


def rank_report(cfg, db, comps, pillar):
    ranked = rank_comps_for_pillar(pillar, comps, db, cfg)
    feasible = [
        dict(
            id=m.comp.comp_id,
            title=m.comp.title,
            source=m.comp.source,
            score=m.score,
            core_cost=m.core_cost,
            remaining_cost=m.remaining_cost,
            backline={i: r.name for i, r in m.backline_fill},
        )
        for m in ranked
    ]
    selected = {m.comp.comp_id for m in ranked}
    rejected = []
    for comp in comps:
        if comp.comp_id not in selected:
            reasons = match_comp_to_box(comp, db, cfg).reasons or ["pillar_mismatch"]
            rejected.append(dict(id=comp.comp_id, title=comp.title, reasons=reasons))
    return dict(pillar=pillar, feasible=feasible, infeasible=rejected)


def quota_summary(cfg, refresh=False):
    helper = resolve_quota_helper_path(cfg)
    if not helper:
        return {"workspaces": [], "error": "未找到 codex-quota.mjs"}
    try:
        data = CodexQuotaSwitcher(
            helper, timeout_sec=35 if refresh else 4
        ).list_workspaces(refresh=refresh)
        keys = (
            "label",
            "shortId",
            "kind",
            "name",
            "isSelected",
            "eligibleForAutoSwitch",
        )
        return {
            "workspaces": [
                {key: row[key] for key in keys if key in row}
                for row in data["workspaces"]
                if isinstance(row, dict)
            ]
        }
    except (CodexBrainError, KeyError, TypeError):
        return {"workspaces": [], "error": "多空间查询失败或超时"}


def preflight_report(config_path=DEFAULT_PATH, *, db=None) -> dict:
    cfg = load_config(config_path)
    db = db or load_box(cfg)
    bp = blueprint_from_bbc_script("测试1", ROOT / "测试1.json", db)
    pool = WorkspacePool(cfg.codex.workspaces, cfg.runtime / "codex_workspaces.json")
    probes = []
    for ws in pool.workspaces:
        info = pool.probe_workspace(ws)
        info.pop("account_hint", None)
        info["login_command"] = format_login_command(info["codex_home"])
        probes.append(info)
    return dict(
        redlines=asdict(cfg.redlines),
        raid_enabled=[p["name"] for p in cfg.pillars if p["enabled_for_raid"]],
        box=dict(
            servants=len(db.servants),
            craft_essences=len(db.craft_essences),
            cost_max=db.cost_max,
            master_lv=db.master_lv,
        ),
        candidates=[
            dict(name=s.name, svt_id=s.svt_id, cost=s.cost, bond=s.effective_bond_rank)
            for s in pick_backline_candidates(db, cfg, [], 30, 5)
        ],
        slots=[s.role for s in bp.slots],
        master_equip_id=bp.master_equip_id,
        workspaces=probes,
        codex_quota_workspaces=quota_summary(cfg),
        bbc_lab_exists=(LAB / "dist/BBchannel64/BBchannel.exe").is_file(),
    )


def patrol_check(config_path=DEFAULT_PATH, max_stale_sec=300, now=None) -> dict:
    cfg = load_config(config_path)
    now = time.time() if now is None else now
    status = RuntimeJournal(cfg.runtime).read_status()
    age = None
    reason = "missing_status"
    if status:
        stamp = status.get("updated_epoch")
        if type(stamp) in (float, int):
            age = now - stamp
        try:
            available = WorkspacePool(
                cfg.codex.workspaces, cfg.runtime / "codex_workspaces.json"
            ).available(now)
        except (AttributeError, OSError, TypeError, ValueError):
            available = []
        if not available or status.get("reason") == "all_workspaces_exhausted":
            reason = "all_workspaces_exhausted"
        elif status.get("state") != "running" or is_stop_requested(cfg):
            reason = "paused"
        elif age is None or not 0 <= age <= max_stale_sec:
            reason = "stale"
        else:
            reason = "running_healthy"
    healthy = reason == "running_healthy"
    return dict(
        healthy=healthy,
        action_needed="none" if healthy else "inspect_and_recover",
        reason=reason,
        age_sec=age,
        status=status,
    )
