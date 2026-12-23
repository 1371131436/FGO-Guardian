"""Offline only. No real Codex process or user authentication files."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from guardian_v2 import (
    AllWorkspacesExhaustedError,
    BudgetExceededError,
    CodexBrain,
    CodexBrainError,
    CodexCallError,
    DEFAULT_ACTION_SCHEMA,
    IncidentBudget,
    REDLINE_PREAMBLE,
    WorkspacePool,
    default_config,
    format_login_command,
    is_quota_error,
    parse_retry_after_seconds,
    probe_workspace,
)

GOOD = dict(
    action="tap",
    x=1279,
    y=719,
    x2=0,
    y2=0,
    seconds=120,
    page="地图",
    reason="test",
    extra="",
    certain=True,
)


class Limits(unittest.TestCase):
    def test_quota(self):
        for phrase in (
            "Your workspace is OUT OF CREDITS",
            "rate_limit_reached",
            "Rate Limit",
            "usage limit",
            "quota exceeded",
            "insufficient_quota",
            "Too many requests",
            "HTTP 429",
        ):
            self.assertTrue(is_quota_error(phrase))
        for phrase in ("HTTP 503", "id 14299", "network error"):
            self.assertFalse(is_quota_error(phrase))

    def test_retry(self):
        for phrase in (
            "Retry-After: 32",
            '"retry_after_seconds": 32',
            "resets in 32s",
            "try again in 32 seconds",
        ):
            self.assertEqual(parse_retry_after_seconds(phrase), 32)
        for phrase in ("429", "retry after 2 minutes", "retry after -3"):
            self.assertIsNone(parse_retry_after_seconds(phrase))

    def test_budget(self):
        clock = Mock(return_value=1)
        budget = IncidentBudget(2, 10, clock)
        budget.consume("first")
        clock.return_value = 11
        with self.assertRaises(BudgetExceededError):
            budget.consume("late")
        self.assertEqual(
            (budget.history, budget.used, budget.remaining, budget.elapsed),
            (["first"], 1, 1, 10),
        )
        budget = IncidentBudget()
        for _ in range(12):
            budget.consume()
        with self.assertRaises(BudgetExceededError):
            budget.consume()


class BrainTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "decision"
        self.state = self.root / "codex_workspaces.json"
        self.clock = Mock(return_value=100)
        self.cfg = default_config()
        self.cfg.runtime_dir = str(self.root)
        self.ws = self.cfg.codex.workspaces
        self.ws.append(dict(name="backup", codex_home=str(self.root / "second")))
        self.cfg.codex.cooldown_sec_on_quota = 80
        self.calls = []
        self.responses = []
        self.brain = CodexBrain(
            self.cfg, runner=self.run_fake, clock=self.clock, codex_bin="mock"
        )
        self.pool = self.brain.pool
        self.popen = self.enterContext(
            patch(
                "guardian_v2.codex_brain.subprocess.Popen",
                side_effect=AssertionError("unexpected process"),
            )
        )

    def run_fake(self, cmd, env, prompt, log, timeout, stop):
        self.calls.append((cmd, env.get("CODEX_HOME"), prompt, log.name, timeout))
        rc, message, result = self.responses.pop(0)
        log.write_text(message, encoding="utf8")
        if result is not None:
            Path(cmd[cmd.index("-o") + 1]).write_text(
                result if isinstance(result, str) else json.dumps(result),
                encoding="utf8",
            )
        return rc

    def decide(self, **kwargs):
        return self.brain.decide(
            self.folder, "analyze", [Path("one.png"), Path("two.png")], **kwargs
        )

    def test_pool(self):
        self.assertEqual(self.pool.available(), self.ws)
        self.assertEqual(self.pool.select_next({"default"}), self.ws[1])
        self.pool.mark_quota_exhausted("default", "out of credits")
        self.pool.mark_transient_failure("backup", "network error")
        restored = WorkspacePool(self.ws, self.state, clock=self.clock)
        self.assertEqual(restored.available(179), self.ws[1:])
        self.assertEqual(restored.available(180), self.ws)
        restored.mark_success("default")
        self.assertEqual(
            json.loads(self.state.read_text())["default"],
            dict(
                cooldown_until=0, last_error="", consecutive_failures=0, calls_total=1
            ),
        )

    def test_workspace_names(self):
        for name in ("../escape", "a:b", "DEFAULT"):
            with self.assertRaises(ValueError):
                WorkspacePool(
                    [self.ws[0], dict(name=name, codex_home=None)], self.state
                )

    def test_probe(self):
        with patch.object(Path, "home", return_value=self.root):
            ws = self.ws[0]
            home = self.root / ".codex"
            self.assertFalse(probe_workspace(ws)["exists"])
            home.mkdir()
            auth = home / "auth.json"
            for invalid in ("", "{", "null", "{}"):
                auth.write_text(invalid)
                self.assertFalse(probe_workspace(ws)["has_auth"])
            auth.write_text(
                json.dumps(
                    dict(
                        auth_mode="chatgpt",
                        tokens=dict(
                            account_id="synthetic-1234",
                            access_token='ignored " value',
                            refresh_token="ignored",
                        ),
                        OPENAI_API_KEY="ignored",
                    )
                )
            )
            self.assertEqual(
                self.pool.probe_workspace(ws),
                dict(
                    name="default",
                    codex_home=str(home.resolve()),
                    exists=True,
                    has_auth=True,
                    auth_mode="chatgpt",
                    account_hint="1234",
                ),
            )
        self.assertEqual(
            format_login_command("a'b"), "$env:CODEX_HOME='a''b'; codex login"
        )

    def test_failover(self):
        self.folder.mkdir()
        meta = self.folder / "meta.json"
        meta.write_text('{"prior":1}')
        self.responses = [
            (1, "out of credits Retry-After: 17 ignored", None),
            (0, "", GOOD),
        ]
        budget = IncidentBudget(1)
        with patch.dict(os.environ, {"CODEX_HOME": "inherited"}):
            self.assertEqual(self.decide(budget=budget), GOOD)
            self.assertEqual(os.environ["CODEX_HOME"], "inherited")
        self.assertEqual(budget.used, 1)
        self.assertEqual(
            [call[1] for call in self.calls], [None, self.ws[1]["codex_home"]]
        )
        cmd, _, prompt, log, timeout = self.calls[0]
        self.assertEqual(
            cmd,
            [
                "mock",
                "exec",
                "--ignore-user-config",
                "--skip-git-repo-check",
                "--ephemeral",
                "-s",
                "read-only",
                "--output-schema",
                str(self.folder / "schema.json"),
                "-o",
                str(self.folder / "decision.json"),
                "-i",
                "one.png",
                "-i",
                "two.png",
                "-",
            ],
        )
        self.assertEqual(prompt, REDLINE_PREAMBLE + "analyze")
        self.assertEqual(log, "cli-default.log")
        self.assertEqual(timeout, self.cfg.codex.call_timeout_sec)
        self.assertEqual(
            json.loads(meta.read_text()), dict(prior=1, workspace_used="backup")
        )
        self.assertEqual(
            json.loads((self.folder / "schema.json").read_text()), DEFAULT_ACTION_SCHEMA
        )
        self.assertEqual(self.pool.state["default"]["cooldown_until"], 117)
        with self.assertRaises(BudgetExceededError):
            self.decide(budget=budget)
        self.assertEqual(len(self.calls), 2)

    def test_wall_limit_stops_failover(self):
        clock = Mock(return_value=0)
        budget = IncidentBudget(1, 5, clock)

        def exhaust(*args):
            clock.return_value = 6
            return self.run_fake(*args)

        self.brain.runner = exhaust
        self.responses = [(1, "out of credits", None)]
        with self.assertRaises(BudgetExceededError):
            self.decide(budget=budget)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][-1], 5)

    def test_exhausted(self):
        self.responses = [(0, "HTTP 429", None), (1, "quota exceeded", None)]
        for _ in range(2):
            with self.assertRaises(AllWorkspacesExhaustedError):
                self.decide()
        self.assertEqual(len(self.calls), 2)
        self.clock.return_value = 180
        self.responses = [(0, "", GOOD)]
        self.assertEqual(self.decide(), GOOD)

    def test_transient_sanitized(self):
        self.responses = [(2, "network error Bearer SYNTHETIC_VALUE", None)]
        with self.assertRaises(CodexCallError) as caught:
            self.decide()
        error = caught.exception
        self.assertEqual((error.returncode, error.workspace), (2, "default"))
        self.assertNotIn(
            "SYNTHETIC_VALUE",
            str(error)
            + error.stderr_snippet
            + self.state.read_text()
            + (self.folder / "cli-default.log").read_text(),
        )
        self.assertEqual(self.pool.available(), self.ws)
        self.assertEqual(len(self.calls), 1)

    def test_invalid(self):
        invalid = ["{", "null", [], {}, dict(GOOD, other=1)]
        for key, values in dict(
            action=["bad"],
            x=[True, -1, 1280],
            x2=[1280],
            y=[720],
            y2=[720],
            seconds=[121, -1, 1.0],
            page=[None],
            extra=[1],
            reason=[False],
            certain=[1],
        ).items():
            invalid.extend(dict(GOOD, **{key: v}) for v in values)
        for result in invalid:
            with self.subTest(result=result), self.assertRaises(CodexCallError):
                self.responses = [(0, "", result)]
                self.decide(budget=IncidentBudget())
        self.assertEqual(self.pool.state["default"]["calls_total"], 0)

    def test_custom_and_stale(self):
        schema = dict(
            type="object",
            properties={"ok": {"type": "boolean"}},
            required=["ok"],
            additionalProperties=False,
        )
        self.responses = [(0, "", {"ok": True}), (0, "", None), (0, "", {"ok": 1})]
        self.assertEqual(self.decide(schema=schema), {"ok": True})
        for _ in range(2):
            with self.assertRaises(CodexCallError):
                self.decide(schema=schema)

    def test_stop_and_implicit_limit(self):
        self.cfg.codex.max_calls_per_incident = 1
        self.brain = CodexBrain(self.cfg, runner=self.run_fake, codex_bin="mock")
        with self.assertRaises(CodexBrainError):
            self.decide(stop_fn=lambda: True)
        self.responses = [(0, "", GOOD)]
        self.decide()
        with self.assertRaises(BudgetExceededError):
            self.decide()
        self.assertEqual(len(self.calls), 1)

    def test_default_runner(self):
        self.brain = CodexBrain(self.cfg, codex_bin="mock")
        self.popen.side_effect = None
        proc = self.popen.return_value
        proc.poll.return_value = 1
        proc.returncode = 1
        proc.communicate.side_effect = [
            subprocess.TimeoutExpired("mock", 0.25),
            (b"network error SYNTHETIC_VALUE", None),
        ]
        with self.assertRaises(CodexCallError):
            self.decide()
        self.assertEqual(proc.communicate.call_count, 2)
        self.assertEqual(
            proc.communicate.call_args_list[0].args[0],
            (REDLINE_PREAMBLE + "analyze").encode(),
        )
        self.assertEqual((self.folder / "cli-default.log").read_text(), "network error")

    def test_kill(self):
        self.brain = CodexBrain(self.cfg, codex_bin="mock")
        self.popen.side_effect = None
        proc = self.popen.return_value
        proc.poll.return_value = None
        with patch("guardian_v2.codex_brain.time.monotonic", side_effect=[0, 200]):
            with self.assertRaises(CodexCallError):
                self.decide()
        with self.assertRaises(CodexBrainError):
            self.decide(stop_fn=Mock(side_effect=[False, False, True]))
        self.assertEqual(proc.kill.call_count, 2)
        self.assertEqual(proc.wait.call_count, 2)
