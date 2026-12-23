"""Offline quota and loopback HTTP integration tests."""

import base64
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, ProxyHandler, build_opener

from guardian_v2 import (
    AllWorkspacesExhaustedError,
    CodexBrain,
    CodexQuotaSwitcher,
    IncidentBudget,
    create_ui_server,
    default_config,
    load_config,
)
from guardian_v2.config import (
    ROOT,
    DEFAULT_PATH,
    atomic_json,
    read_json,
    resolve_quota_helper_path,
)

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="


class SwitchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = default_config()
        self.cfg.runtime_dir = str(self.root)
        self.helper = self.root / "codex-quota.mjs"
        self.helper.touch()
        self.cfg.codex.quota_helper_script = str(self.helper)
        self.runner = Mock()
        self.switcher = CodexQuotaSwitcher(
            self.helper, node_bin="node", runner=self.runner
        )
        self.homes = []
        self.budget = IncidentBudget(1)

    def respond(self, *responses):
        self.runner.side_effect = [
            subprocess.CompletedProcess([], 0, json.dumps(r)) for r in responses
        ]

    def test_commands(self):
        self.assertEqual(resolve_quota_helper_path(self.cfg), self.helper)
        self.assertIsInstance(CodexBrain(self.cfg).switcher, CodexQuotaSwitcher)
        self.assertFalse(CodexBrain(self.cfg, switcher=False).switcher)
        self.respond({"workspaces": [{"label": "A"}]}, {}, {"switched": False})
        self.assertEqual(
            self.switcher.list_workspaces(False)["workspaces"][0]["label"], "A"
        )
        self.switcher.list_workspaces()
        self.switcher.switch_if_needed(["A", "B"])
        self.assertEqual(
            [c.args[0] for c in self.runner.call_args_list],
            [
                ["node", str(self.helper), "workspaces", "--no-refresh"],
                ["node", str(self.helper), "workspaces"],
                [
                    "node",
                    str(self.helper),
                    "switch-if-needed",
                    "--force-switch",
                    "--exclude",
                    "A,B",
                ],
            ],
        )
        self.assertNotIn("CODEX_HOME", self.runner.call_args.kwargs["env"])

    def decide(self, failures):
        def cli(cmd, env, prompt, log, timeout, stop):
            self.homes.append(env.get("CODEX_HOME"))
            if len(self.homes) <= failures:
                log.write_text("out of credits", encoding="utf8")
                return 1
            atomic_json(
                Path(cmd[cmd.index("-o") + 1]),
                dict(
                    action="wait",
                    certain=True,
                    page="",
                    reason="",
                    extra="",
                    x=0,
                    y=0,
                    x2=0,
                    y2=0,
                    seconds=2,
                ),
            )
            return 0

        self.brain = CodexBrain(self.cfg, runner=cli, switcher=self.switcher)
        return self.brain.decide(self.root, "test", [], budget=self.budget)

    change = dict(
        switched=True,
        status="switched",
        fromWorkspace={"accountId": "A"},
        activeWorkspace={"accountId": "B", "label": "Workspace B"},
        attemptedWorkspaces=[],
    )

    def test_retry(self):
        self.respond(self.change)
        self.assertEqual(self.decide(1)["action"], "wait")
        self.assertEqual(self.homes, [None, None])
        self.assertEqual(self.budget.used, 1)
        self.assertEqual(
            read_json(self.root / "meta.json")["switched_workspace"], "Workspace B"
        )

    def test_exhausted(self):
        self.respond(
            self.change,
            dict(switched=False, status="exhausted", fromWorkspace={"accountId": "B"}),
        )
        with self.assertRaises(AllWorkspacesExhaustedError):
            self.decide(2)
        self.assertEqual(self.runner.call_args.args[0][-2:], ["--exclude", "A,B"])
        self.assertFalse(self.brain.pool.available())
        self.assertEqual(self.budget.used, 1)

    def test_repeated_workspace(self):
        self.respond(self.change, self.change)
        with self.assertRaises(AllWorkspacesExhaustedError):
            self.decide(2)

    def test_helper_failure_uses_home(self):
        self.runner.side_effect = subprocess.TimeoutExpired("node", 1)
        self.cfg.codex.workspaces.append(dict(name="alternate", codex_home="other"))
        self.decide(1)
        self.assertEqual(self.homes, [None, "other"])
        self.assertEqual(self.budget.used, 1)

    def test_no_switch_uses_home(self):
        self.respond({"switched": False, "fromWorkspace": {"accountId": "A"}})
        self.cfg.codex.workspaces.append(dict(name="alternate", codex_home="other"))
        self.decide(1)
        self.assertEqual(self.homes, [None, "other"])
        self.assertEqual(self.runner.call_count, 1)


class WebTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "raid_v2.json"
        from dataclasses import asdict
        from guardian_v2.config import load_config
        raw = asdict(load_config())
        acc_path = self.root / "account.json"
        svt_path = self.root / "servant_info.json"
        mst_path = self.root / "master_info.json"
        atomic_json(
            svt_path,
            {
                "刑部姬": {"SN": "603100", "star": 5, "class": "Assassin", "other_name": ["宅姬"]},
                "斯卡哈": {"SN": "301300", "star": 5, "class": "Lancer", "other_name": ["师匠"]},
                "梵高〔矿工〕": {"SN": "305900", "star": 4, "class": "Lancer", "other_name": ["矿工"]},
                "牛若丸": {"SN": "401400", "star": 3, "class": "Rider", "other_name": ["小牛"]},
                "玛修·基列莱特": {"SN": "800100", "star": 4, "class": "Shielder", "other_name": ["玛修"]},
                "阿尔托莉雅": {"SN": "100100", "star": 5, "class": "Saber", "other_name": ["呆毛"]},
            },
        )
        atomic_json(mst_path, {"决战服": {"SN": "17", "id": 17}})
        atomic_json(
            acc_path,
            {
                "userGame": [{"costMax": 117, "actMax": 150, "lv": 190}],
                "userEquip": [{"equipId": 210, "lv": 10}],
                "userSvt": [
                    {"id": i, "svtId": sid, "lv": 80, "skillLv1": 10, "skillLv2": 10, "skillLv3": 10, "treasureDeviceLv1": 5}
                    for i, sid in enumerate([603100, 305900, 401400, 800100, 100100], 1)
                ],
                "userSvtCollection": [
                    {"svtId": sid, "friendshipRank": 5, "friendship": 100000}
                    for sid in [603100, 305900, 401400, 800100, 100100]
                ],
            },
        )
        raw["account_dump_path"] = str(acc_path)
        raw["servant_info_path"] = str(svt_path)
        raw["master_info_path"] = str(mst_path)
        raw["bbc_settings_dir"] = str(self.root / "settings")
        (self.root / "settings").mkdir(exist_ok=True)
        raw["runtime_dir"] = str(self.root / "runtime/v2")
        raw["codex"]["quota_helper_script"] = str(self.root / "mock.mjs")
        Path(raw["codex"]["quota_helper_script"]).touch()
        raw["codex"]["workspaces"] = [dict(name="fixture", codex_home=str(self.root))]
        atomic_json(self.path, raw)
        self.workspaces = self.enterContext(
            patch.object(
                CodexQuotaSwitcher,
                "list_workspaces",
                return_value=dict(
                    activeSessionId="private",
                    workspaces=[dict(label="A", isSelected=True)],
                ),
            )
        )
        server = self.enterContext(create_ui_server(self.path, port=0))
        thread = threading.Thread(
            target=server.serve_forever, args=(0.02,), daemon=True
        )
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.opener = build_opener(ProxyHandler({}))

    def request(self, route, body=None, status=200, **headers):
        req = Request(
            self.url + route,
            None if body is None else json.dumps(body).encode(),
            {"Content-Type": "application/json", **headers},
        )
        try:
            response = self.opener.open(req, timeout=10)
        except HTTPError as exc:
            response = exc
        with response:
            data = response.read()
            self.assertEqual(response.code, status, data[:300])
            return (
                json.loads(data)
                if response.headers.get_content_type() == "application/json"
                else data
            )

    def upload(self, kind, name, data, status=200):
        return self.request(
            "/api/upload", dict(kind=kind, filename=name, content_b64=data), status
        )

    def test_state_and_tools(self):
        self.assertIn(b"FGO", self.request("/"))
        state = self.request("/api/state")
        self.assertTrue(state["servants"])
        self.assertTrue(state["config"]["pillars"])
        self.assertIn("测试1.json", state["scripts"])
        self.assertFalse(state["preflight"]["redlines"]["allow_saint_quartz_ap"])
        self.assertEqual(self.request("/api/preflight", {})["master_equip_id"], 17)
        self.workspaces.assert_called_with(refresh=False)
        data = self.request("/api/workspaces", {})
        self.workspaces.assert_called_with(refresh=True)
        self.assertTrue(data["workspaces"][0]["isSelected"])
        self.assertNotIn("private", str(data))
        result = self.request("/api/match-comps", dict(source="测试1.json"))
        self.assertIn("infeasible", result)
        self.assertEqual(result["feasible"][0]["title"], "测试1")
        self.request("/api/match-comps", dict(source="../private.json"), 400)

    def test_blueprint_roundtrip(self):
        image = self.upload("image", "一队.png", PNG)["path"]
        self.assertEqual((ROOT / image).parent, self.root / "runtime/v2/blueprints")
        self.assertEqual(self.request("/assets/" + quote(image)), base64.b64decode(PNG))
        script = self.upload(
            "script",
            "作业.json",
            base64.b64encode((ROOT / "测试1.json").read_bytes()).decode(),
        )
        self.assertEqual(script["slots"]["1"], "support")
        self.assertEqual(script["master_equip"], 17)
        self.request("/assets/" + quote(script["path"]), status=404)
        raw = read_json(self.path)
        raw["pillars"] = [
            dict(
                name="A",
                enabled_for_raid=True,
                presets=[
                    dict(
                        name="队伍",
                        image=image,
                        script=script["path"],
                        enabled=True,
                        notes="测试",
                    )
                ],
            )
        ]
        self.request("/api/config", raw)
        self.assertEqual(load_config(self.path).pillars, raw["pillars"])
        self.assertEqual(read_json(self.path), raw)
        self.assertIn(image, self.request("/api/state")["assets"])

    def test_redlines_and_paths_locked(self):
        before = self.path.read_bytes()
        for key, value in [
            ("allow_saint_quartz_ap", True),
            ("allow_exp_feeding", True),
            ("sell_all_on_full", False),
            ("sell_rarities", [1]),
        ]:
            raw = read_json(self.path)
            raw["redlines"][key] = value
            self.request("/api/config", raw, 400)
        raw = read_json(self.path)
        raw["codex"]["quota_helper_script"] = "other.mjs"
        self.request("/api/config", raw, 400)
        self.assertEqual(self.path.read_bytes(), before)

    def test_bad_uploads_and_traversal(self):
        with patch("guardian_v2.web_ui.LIMIT", 32):
            self.upload("image", "large.png", PNG, 400)
        for name in ("../a.png", r"..\a.png", "file:bad.png", "a.exe"):
            self.upload("image", name, PNG, 400)
        self.upload("image", "a.jpg", PNG, 400)
        self.upload("script", "a.json", "e30=", 400)
        self.upload("script", "a.json", "%%%", 400)
        for path in (
            "../raid_v2.json",
            "%2e%2e%5csecret.png",
            "runtime/v2/live_test.png",
            "start-button.png",
        ):
            self.request("/assets/" + path, status=404)
        self.request("/api/config", {}, 403, Origin="https://example.org")
        with self.assertRaises(ValueError):
            create_ui_server(self.path, host="0.0.0.0", port=0)
