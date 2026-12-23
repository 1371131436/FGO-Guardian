"""BBC notice parsing and durable watchdog snapshots."""

import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import atomic_json, read_json


@dataclass(frozen=True)
class StopEvent:
    kind: str
    raw_text: str
    servant_hint: str | None = None
    bond_level: int | None = None


_PATTERNS = {
    "max_bond": r"从者羁绊满级|羁绊满级|羁绊已满|绊满",
    "full_box": r"满仓|持有数|灵基持有|从者已满|种火已满|仓库已满|已达上限",
    "pillar_defeated": r"讨伐完成|已被击败|压制完成|活动已结束|柱子已击败|无法出击",
    "ap_empty": r"苹果不足|体力不足|AP不足|无可用苹果",
    "count_done": r"已完成设定次数|次数已达|次数用完",
    "user_stopped": r"用户退出|手动停止",
}


def classify_notice(text: str) -> StopEvent:
    for kind, pattern in _PATTERNS.items():
        match = re.search(pattern, text, re.I)
        if not match:
            continue
        if kind != "max_bond":
            return StopEvent(kind, text)
        level = re.search(r"(?<!\d)(1[0-5])(?!\d)", text)
        before, after = text[: match.start()], text[match.end() :]
        trim = " \n\t:：，,。!！【】[]（）()「」"

        def clean(part):
            return re.sub(
                r"(?:[Ll][Vv]\.?\s*)?\d+级?|从者|等级|羁绊值?", "", part
            ).strip(trim)

        hint = clean(after) or clean(before)
        return StopEvent(kind, text, hint or None, int(level[1]) if level else None)
    return StopEvent("unknown", text)


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


class RuntimeJournal:
    def __init__(self, runtime_dir: Path):
        self.status_path = Path(runtime_dir) / "status.json"
        self.events_path = Path(runtime_dir) / "events.jsonl"

    def log_event(self, kind: str, **payload):
        self.events_path.parent.mkdir(parents=True, exist_ok=True)
        row = dict(payload, kind=kind, timestamp=_iso(time.time()))
        with self.events_path.open("a", encoding="utf8") as stream:
            stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")

    def write_status(self, state: str, **fields):
        now = time.time()
        atomic_json(
            self.status_path,
            dict(fields, state=state, updated_at=_iso(now), updated_epoch=now),
        )

    def read_status(self) -> dict | None:
        try:
            data = read_json(self.status_path)
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None
