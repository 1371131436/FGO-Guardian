"""Phase 1 policy and BBC profile generation. Relative paths use the project root."""

from __future__ import annotations

import json
import os
import tempfile
import unicodedata
from copy import deepcopy
from dataclasses import InitVar, asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATH = ROOT / "raid_v2.json"
DEFAULT_BBC_DIR = os.environ.get("FGO_BBC_DIR", "C:/BBchannel")
DEFAULT_MUMU_DIR = os.environ.get(
    "FGO_MUMU_DIR", "C:/Program Files/Netease/MuMuPlayer-12.0"
)
DEFAULT_CHALDEA_DIR = os.environ.get("FGO_CHALDEA_DIR", "C:/chaldea")


def original_bbc_dir(config: "GuardianV2Config | None" = None) -> Path:
    if config is not None and config.bbc_settings_dir:
        settings = Path(config.bbc_settings_dir)
        if settings.name.lower() == "settings":
            return settings.parent
    return Path(DEFAULT_BBC_DIR)
DREAMFIRE = (
    (800100, "玛修·基列莱特", "玛修"),
    (2800100, "奥伯龙", "奥伯龙"),
    (604200, "光之高扬斯卡娅", "杀狐"),
    (2300900, "谜之代行者C.I.E.L", "希耶尔"),
    (4000100, "U－奥尔加玛丽", "所长"),
    (504500, "阿尔托莉雅·Caster", "C呆"),
    (2800900, "Phantasmoon", "批阶公主"),
)
EXCLUDED = (
    (202000, "伊什塔尔", "弓凛"),
    (704700, "阿尔托莉雅·卡斯特(Berserker)", "汇呆"),
    (1001800, "Kazuradrop", "糖果藤蔓"),
    (2801100, "堤丰·厄斐墨洛斯", "果子龙"),
)


@dataclass
class Redlines:
    allow_saint_quartz_ap: bool = False
    allow_saint_quartz_continue: bool = False
    allow_command_spell_continue: bool = True
    allow_exp_feeding: bool = False
    sell_only_exp_unlocked: bool = True
    sell_rarities: list[int] = field(default_factory=lambda: list(range(1, 6)))
    sell_all_on_full: bool = True
    apple_policy: str = "any_non_sq"


@dataclass(frozen=True)
class Identity:
    svt_id: int
    name: str
    alias: str


@dataclass(frozen=True)
class DreamfireEntry(Identity):
    allow_backline_bond: bool


@dataclass
class BondPolicy:
    backline_prefer_max_bond: int = 10
    dreamfire_whitelist: list[DreamfireEntry] = field(
        default_factory=lambda: [
            DreamfireEntry(*row, row[0] == 800100) for row in DREAMFIRE
        ]
    )
    backline_exclude: list[Identity] = field(
        default_factory=lambda: [Identity(*row) for row in EXCLUDED]
    )


@dataclass
class Codex:
    workspaces: list[dict] = field(
        default_factory=lambda: [{"name": "default", "codex_home": None}]
    )
    max_calls_per_incident: int = 12
    call_timeout_sec: int = 150
    cooldown_sec_on_quota: int = 1800
    # Like chaldea_dir, keep the optional override out of legacy asdict output.
    quota_helper_script: InitVar[str | None] = None

    def __post_init__(self, quota_helper_script):
        self.quota_helper_script = quota_helper_script


@dataclass
class Timeouts:
    poll_interval_sec: int = 15
    support_search_max_sec: int = 480
    battle_stall_max_sec: int = 300
    trial_battle_max_sec: int = 240


@dataclass
class GuardianV2Config:
    version: str = "2.0"
    runtime_dir: str = "runtime/v2"
    bbc_settings_dir: str = field(default_factory=lambda: f"{DEFAULT_BBC_DIR}/settings")
    account_dump_path: str = "fgo-cn-android-statistics.json"
    servant_info_path: str = field(
        default_factory=lambda: f"{DEFAULT_BBC_DIR}/servant_info_CH.json"
    )
    master_info_path: str = field(
        default_factory=lambda: f"{DEFAULT_BBC_DIR}/master_info.json"
    )
    redlines: Redlines = field(default_factory=Redlines)
    bond_policy: BondPolicy = field(default_factory=BondPolicy)
    codex: Codex = field(default_factory=Codex)
    timeouts: Timeouts = field(default_factory=Timeouts)
    pillars: list[dict] = field(
        default_factory=lambda: [
            dict(
                name="测试1",
                image="测试1.png",
                script="测试1.json",
                enabled_for_raid=False,
            )
        ]
    )
    keep_farming_while_any_pillar_alive: bool = True
    # Optional import paths keep the original v2 asdict schema intact.
    chaldea_dir: InitVar[str] = DEFAULT_CHALDEA_DIR
    chaldea_comps_dir: InitVar[str] = "runtime/v2/chaldea_comps"

    def __post_init__(self, chaldea_dir, chaldea_comps_dir):
        self.chaldea_dir = chaldea_dir
        self.chaldea_comps_dir = chaldea_comps_dir

    @property
    def runtime(self):
        return ROOT / self.runtime_dir

    def validate(self):
        r = self.redlines
        if self.version != "2.0":
            raise ValueError("version")
        for key, expected in vars(Redlines()).items():
            value = getattr(r, key)
            if type(value) is not type(expected):
                raise ValueError(key)
            if (
                key
                in (
                    "allow_saint_quartz_ap",
                    "allow_saint_quartz_continue",
                    "allow_exp_feeding",
                    "sell_only_exp_unlocked",
                )
                and value is not expected
            ):
                raise ValueError(key)
        if (
            not r.sell_all_on_full
            or any(type(i) is not int for i in r.sell_rarities)
            or sorted(r.sell_rarities) != list(range(1, 6))
        ):
            raise ValueError("必须变还全部未锁定的 1★–5★ 种火")
        if r.apple_policy not in ("any_non_sq", "none"):
            raise ValueError("apple policy")
        for key, value in vars(self).items():
            if key.endswith(("_dir", "_path")) and (
                not isinstance(value, str) or not value.strip()
            ):
                raise ValueError(key)
        b = self.bond_policy
        if (
            type(b.backline_prefer_max_bond) is not int
            or not 0 <= b.backline_prefer_max_bond <= 15
        ):
            raise ValueError("bond preference")
        seen = set()
        for entry in b.dreamfire_whitelist + b.backline_exclude:
            if (
                type(entry.svt_id) is not int
                or entry.svt_id <= 0
                or entry.svt_id in seen
                or not all(
                    isinstance(s, str) and s.strip() for s in (entry.name, entry.alias)
                )
                or type(getattr(entry, "allow_backline_bond", False)) is not bool
            ):
                raise ValueError("invalid bond policy entry")
            seen.add(entry.svt_id)
        for obj in (self.codex, self.timeouts):
            for key, value in vars(obj).items():
                if key == "quota_helper_script":
                    if value is not None and (
                        not isinstance(value, str) or not value.strip()
                    ):
                        raise ValueError(key)
                    continue
                if key != "workspaces" and (type(value) is not int or value <= 0):
                    raise ValueError(key)
        if not isinstance(self.codex.workspaces, list) or not self.codex.workspaces:
            raise ValueError("workspaces")
        for ws in self.codex.workspaces:
            if (
                not isinstance(ws, dict)
                or not isinstance(ws.get("name"), str)
                or not ws["name"]
                or not isinstance(ws.get("codex_home"), (str, type(None)))
            ):
                raise ValueError("workspace")
        if (
            type(self.keep_farming_while_any_pillar_alive) is not bool
            or not isinstance(self.pillars, list)
            or any(
                not isinstance(p, dict) or type(p.get("enabled_for_raid")) is not bool
                for p in self.pillars
            )
        ):
            raise ValueError("pillars")
        names = set()
        for pillar in self.pillars:
            name = pillar.get("name")
            if not isinstance(name, str) or not name.strip() or name.strip() in names:
                raise ValueError("柱子名称为空或重复")
            names.add(name.strip())
            rows = pillar.get("presets", pillar.get("blueprints", []))
            if not isinstance(rows, list):
                raise ValueError("presets")
            for row in rows:
                if isinstance(row, str):
                    row = {"script": row}
                if (
                    not isinstance(row, dict)
                    or type(row.get("enabled", True)) is not bool
                    or not all(
                        isinstance(row.get(k, ""), str)
                        for k in ("name", "image", "script", "notes")
                    )
                    or (row.get("enabled", True) and not row.get("script", "").strip())
                ):
                    raise ValueError("启用的预设需要 BBC 脚本，请检查预设字段")


def resolve_quota_helper_path(config) -> Path | None:
    override = config.codex.quota_helper_script
    path = (
        ROOT / Path(override).expanduser()
        if override
        else Path.home() / ".gemini/config/skills/codex-worker/scripts/codex-quota.mjs"
    )
    return path if path.is_file() else None


def _stop_paths(config):
    return config.runtime / "STOP", ROOT / "runtime/stop"


def is_stop_requested(config: GuardianV2Config) -> bool:
    return any(path.exists() for path in _stop_paths(config))


def touch_stop_files(config: GuardianV2Config):
    for path in _stop_paths(config):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()


def default_config() -> GuardianV2Config:
    return GuardianV2Config()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def load_config(path=DEFAULT_PATH) -> GuardianV2Config:
    target = Path(path)
    if target == DEFAULT_PATH and not target.exists():
        return default_config()
    return config_from_dict(read_json(target))


def config_from_dict(data) -> GuardianV2Config:
    raw = deepcopy(data)
    try:
        if raw["version"] != "2.0":
            raise ValueError("version")
        bond = raw["bond_policy"]
        bond["dreamfire_whitelist"] = [
            DreamfireEntry(**e) for e in bond["dreamfire_whitelist"]
        ]
        bond["backline_exclude"] = [Identity(**e) for e in bond["backline_exclude"]]
        for key, schema in (
            ("redlines", Redlines),
            ("bond_policy", BondPolicy),
            ("codex", Codex),
            ("timeouts", Timeouts),
        ):
            raw[key] = schema(**raw[key])
        cfg = GuardianV2Config(**raw)
        cfg.validate()
        return cfg
    except (KeyError, TypeError) as exc:
        raise ValueError("invalid v2 configuration") from exc


def atomic_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    f = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    )
    temp = Path(f.name)
    try:
        with f:
            json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.write("\n")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def write_default_config(path=DEFAULT_PATH):
    atomic_json(Path(path), asdict(default_config()))


def _normalized(value):
    return "".join(
        c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum()
    )


def _quartz(value):
    return any(
        t in _normalized(value) for t in ("stone", "quartz", "sq", "圣晶石", "聖晶石")
    )


def _sanitize(value, apple=False):
    if isinstance(value, dict):
        for key, item in value.items():
            is_apple = apple or "apple" in _normalized(key) or "苹果" in key
            if _quartz(key):
                if apple:
                    raise ValueError("quartz in apple selection")
                value[key] = 0
            else:
                _sanitize(item, is_apple)
    elif isinstance(value, list):
        for item in value:
            _sanitize(item, apple)
    elif apple and isinstance(value, str) and _quartz(value):
        raise ValueError("quartz in apple selection")


def enforce_bbc_redlines(
    raw_script: dict,
    config: GuardianV2Config,
    *,
    allow_dreamfire_names: list[str] | None = None,
    battle_mode: str = "continuous",
) -> dict:
    config.validate()
    if not isinstance(raw_script, dict):
        raise ValueError("expected BBC object")
    # Dreamfire is always handled by Guardian, never by suppressing BBC stops.
    if allow_dreamfire_names:
        raise ValueError("BBC friendship bypass disabled")
    script = deepcopy(raw_script)
    _sanitize(script)
    continuous = battle_mode == "continuous"
    script.update(
        connectMode="MuMuApi",
        fullFriendshipStop=1,
        ignoreFriendship="",
        clearAP=int(continuous),
        allowOtherApple=int(
            continuous and config.redlines.apple_policy == "any_non_sq"
        ),
    )
    return script


def write_sanitized_profile(
    src_script_path: Path,
    config: GuardianV2Config,
    out_name: str | None = None,
    **kwargs,
) -> Path:
    src = Path(src_script_path)
    name = src.name if out_name is None else out_name
    if Path(name).name != name or Path(name).suffix.lower() != ".json" or ":" in name:
        raise ValueError("expected JSON filename")
    out = config.runtime / "profiles" / name
    if out.resolve() == src.resolve() or out.resolve().is_relative_to(
        original_bbc_dir(config).resolve()
    ):
        raise ValueError("protected source")
    atomic_json(out, enforce_bbc_redlines(read_json(src), config, **kwargs))
    return out
