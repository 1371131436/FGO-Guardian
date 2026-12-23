"""Offline reports and lab-only raid supervision."""

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from guardian_v2 import BBCController, CodexBrain, GuardianV2Engine, RuntimeJournal
from guardian_v2 import (
    FastExpSellDriver,
    FullBoxClearer,
    MuMuIpcClient,
    SellSafetyError,
)
from guardian_v2.mumu_ipc import DEFAULT_ROOT
from guardian_v2.config import (
    DEFAULT_PATH,
    ROOT,
    load_config,
    is_stop_requested,
    touch_stop_files,
)
from guardian_v2 import (
    ChaldeaCatalog,
    load_comps_from_dir,
    make_tier3_provider,
    create_ui_server,
)
from guardian_v2.patrol import load_box, patrol_check, preflight_report, rank_report


class LabMonitor:
    """Observe an already running lab. Unverified UI transactions fail closed."""

    def __init__(self, cfg, bbc):
        import health
        import device

        self.process_ctl, self.device = health, device
        self.cfg, self.bbc = cfg, bbc
        self.previous = None

    def stop_requested(self):
        return is_stop_requested(self.cfg)

    def screenshot(self):
        from PIL import Image

        return Image.fromarray(self.device.screen()[:, :, ::-1])

    def screen_state(self):
        hwnd, _ = self.bbc.verify_lab()
        if self.device.idle(self.bbc.windows.bbc.capture(hwnd)) is not False:
            return "bbc_idle_or_unknown"
        current = self.device.thumb(self.device.screen())
        moved = self.previous is None or self.device.diff(self.previous, current) > 16
        if moved:
            self.previous = current
        return dict(state="battle", progress=moved)


def local_comps(cfg, db, source=None):
    desktop = ROOT / cfg.chaldea_dir
    paths = (
        [Path(source)]
        if source
        else [
            ROOT / cfg.chaldea_comps_dir,
            desktop / "userdata/user/userdata.json",
            ROOT / "runtime/bbc-lab/settings",
            ROOT / "测试1.json",
        ]
    )
    catalog = ChaldeaCatalog(desktop, db)
    comps = {}
    for path in paths:
        for comp in load_comps_from_dir(path, db, catalog):
            comps.setdefault(comp.comp_id, comp)
    return list(comps.values())


def match_report(cfg, source, pillar):
    db = load_box(cfg)
    comps = local_comps(cfg, db, source)
    return rank_report(cfg, db, comps, pillar)


def _sell_exp(args, ipc_factory, sell_driver_factory, clearer_factory, bbc_factory):
    if args.resume_bbc and args.dry_run:
        raise ValueError("--resume-bbc cannot be used with --dry-run")
    if args.max_batches < 1 or not 1 <= args.count <= 9999 or args.mumu_index < 0:
        raise ValueError("invalid batch limit, count or instance")
    cfg = load_config(args.config)
    pillar = args.pillar or next(
        (p["name"] for p in cfg.pillars if p["enabled_for_raid"]), ""
    )
    navigate = args.return_to_pillar or args.resume_bbc
    if navigate and not pillar:
        raise ValueError("no target pillar")
    if is_stop_requested(cfg):
        raise SellSafetyError("STOP requested")
    ctl = None
    if args.resume_bbc:
        if args.mumu_index != 1:
            raise ValueError("bbc-lab targets MuMu instance 1")
        ctl = bbc_factory(cfg)
        ctl.verify_lab()
    with ipc_factory(args.mumu_root, args.mumu_index) as ipc:
        driver = sell_driver_factory(cfg, ipc, dry_run=args.dry_run)
        clearer = clearer_factory(cfg, driver, RuntimeJournal(cfg.runtime))
        result = clearer.clear_all_exp(
            pillar,
            max_batches=args.max_batches,
            dry_run=args.dry_run,
            return_to_pillar=navigate,
        )
    ok = result.cleared_all and (not navigate or result.returned_to_pillar)
    if args.dry_run and result.batches == 1 and not result.cleared_all:
        ok = True
    ok = ok and not is_stop_requested(cfg)
    if ok and ctl is not None:
        ctl.set_battle_count(args.count)
        if is_stop_requested(cfg):
            raise SellSafetyError("STOP before start")
        ctl.start_and_confirm()
    return dict(
        ok=ok,
        dry_run=args.dry_run,
        pillar=pillar,
        resumed=ok and ctl is not None,
        cards_are_lower_bound=True,
        **asdict(result),
    )


def main(
    argv=None,
    driver_factory=LabMonitor,
    *,
    ipc_factory=None,
    sell_driver_factory=None,
    clearer_factory=None,
    bbc_factory=None,
):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for command in (
        "ui",
        "preflight",
        "status",
        "patrol-check",
        "stop",
        "run",
        "match-comps",
        "sell-exp",
    ):
        p = sub.add_parser(command)
        p.add_argument("--config", default=DEFAULT_PATH)
        if command == "sell-exp":
            p.add_argument("--dry-run", action="store_true")
            p.add_argument("--pillar")
            p.add_argument("--return-to-pillar", action="store_true")
            p.add_argument("--resume-bbc", action="store_true")
            p.add_argument("--count", type=int, default=999)
            p.add_argument("--max-batches", type=int, default=5)
            p.add_argument("--mumu-root", default=DEFAULT_ROOT)
            p.add_argument("--mumu-index", type=int, default=1)
        if command == "ui":
            p.add_argument("--host", choices=["127.0.0.1"], default="127.0.0.1")
            p.add_argument("--port", type=int, default=8765)
            p.add_argument("--no-open", action="store_true")
        if command == "match-comps":
            p.add_argument("--source")
            p.add_argument("--pillar")
        if command == "run":
            p.add_argument("--once", action="store_true")
            p.add_argument("--allow-sample", action="store_true")
        if command == "patrol-check":
            p.add_argument("--max-stale-sec", type=int, default=300)
    args = parser.parse_args(argv)
    if args.command == "sell-exp":
        try:
            report = _sell_exp(
                args,
                ipc_factory or MuMuIpcClient,
                sell_driver_factory or FastExpSellDriver,
                clearer_factory or FullBoxClearer,
                bbc_factory or BBCController,
            )
        except Exception as exc:
            report = dict(ok=False, error=str(exc))
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report["ok"] else 2
    if args.command == "ui":
        import webbrowser

        with create_ui_server(args.config, host=args.host, port=args.port) as server:
            url = f"http://127.0.0.1:{server.server_port}/"
            print(url, flush=True)
            if not args.no_open:
                webbrowser.open(url)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
        return 0
    code = 0
    cfg = load_config(args.config)
    journal = RuntimeJournal(cfg.runtime)
    if args.command == "preflight":
        report = preflight_report(args.config)
    elif args.command == "patrol-check":
        report = patrol_check(args.config, args.max_stale_sec)
        code = 0 if report["healthy"] else 2
    elif args.command == "status":
        report = journal.read_status()
    elif args.command == "match-comps":
        if args.source and not Path(args.source).exists():
            parser.error("Missing source")
        pillar = args.pillar or next(
            (p["name"] for p in cfg.pillars if p["enabled_for_raid"]), ""
        )
        report = match_report(cfg, args.source, pillar)
    elif args.command == "stop":
        touch_stop_files(cfg)
        report = {"stop_requested": True}
    else:
        if not any(p["enabled_for_raid"] for p in cfg.pillars):
            if not args.allow_sample or not cfg.pillars:
                parser.error(
                    "No raid pillars enabled. Use --allow-sample for the sample only."
                )
            cfg.pillars[0]["enabled_for_raid"] = True
        if is_stop_requested(cfg):
            journal.write_status("stopped")
            return 0
        for pillar in cfg.pillars:
            if "presets" in pillar:
                pillar["presets"] = [
                    row
                    for row in pillar["presets"]
                    if isinstance(row, str) or row.get("enabled", True)
                ]
        bbc = BBCController(cfg)
        db = load_box(cfg)
        engine = GuardianV2Engine(
            cfg,
            db,
            bbc,
            CodexBrain(cfg),
            driver_factory(cfg, bbc),
            journal=journal,
            tier3_provider=make_tier3_provider(
                lambda pillar: local_comps(cfg, db), db, cfg
            ),
        )
        engine.run_loop(1 if args.once else None)
        report = journal.read_status()
        if report["state"] == "paused":
            code = 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
