"""The backend on top of agent_cli: version detection, pinned config arguments, failures that stop a run.

A scripted stand-in for `claude` / `codex` answers `--version`, rejects chosen arguments like the real
CLIs do, and prints one planned output per model call (the outputs are the measured ones of test_agent_cli).
"""
import contextlib
import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ALL_COMPLETED, wait
from dataclasses import replace
from pathlib import Path
from unittest import mock

from tests.test_agent_cli import CLAUDE_AUTH_RESULT, CODEX_LIMIT_STREAM, lines, turn_failed
from wikiskill import backends, cli
from wikiskill.backends import (
    AgentResult,
    BackendConfig,
    BackendError,
    Budget,
    BudgetExceeded,
    ClaudeBackend,
    UsageLimitReached,
    make_backend,
)
from wikiskill.config import ConfigError, Suite, Task
from wikiskill.rollout import run_tasks

try:
    import tomllib
except ImportError:  # Python 3.10
    tomllib = None

SCRIPT = r'''
import json, os, sys
with open(os.environ["SCRIPTED_CLI_PLAN"], encoding="utf-8") as f:
    plan = json.load(f)
args = sys.argv[1:]
sys.stdin.buffer.read()
with open(plan["record"], encoding="utf-8") as f:
    calls = sum(1 for line in f if json.loads(line) != ["--version"])
with open(plan["record"], "a", encoding="utf-8") as f:
    f.write(json.dumps(args) + "\n")
if args == ["--version"]:
    sys.stderr.write(plan.get("version_stderr", ""))
    print(plan.get("version", "no version here"))
    sys.exit(plan.get("version_exit", 0))
for flag in plan.get("reject", []):
    if flag in args:
        sys.stdout.write(plan.get("banner", ""))
        sys.stderr.write("error: unknown option '%s'\n" % flag)
        sys.exit(1)
out = plan["outputs"][min(calls, len(plan["outputs"]) - 1)]
sys.stdout.buffer.write(out.get("stdout", "").encode("utf-8"))
sys.stderr.write(out.get("stderr", ""))
sys.exit(out.get("exit", 0))
'''
OK_RESULT = {"type": "result", "subtype": "success", "is_error": False, "result": "OK", "total_cost_usd": 0.25}
OK = {"stdout": json.dumps(OK_RESULT)}
AUTH = {"stdout": json.dumps(CLAUDE_AUTH_RESULT), "exit": 1}
CODEX_OK = {"stdout": lines([{"type": "item.completed", "item": {"type": "agent_message", "text": "OK"}},
                             {"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 1}}])}
NEW_CLAUDE, OLD_CLAUDE = "2.1.325 (Claude Code)", "2.1.100 (Claude Code)"
# the example of docs/CONFIGURATION.md, section 3, as users of 0.11.0 wrote it
DOC_AGENT_ARGS = ["-p", "--safe-mode", "--output-format", "stream-json", "--verbose",
                  "--permission-mode", "acceptEdits", "--allowedTools", "Bash,Read,Write,Edit",
                  "--disallowedTools", "WebFetch,WebSearch", "--no-session-persistence"]


class ScriptedCLITestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "bin").mkdir()
        script = self.root / "scripted_cli.py"
        script.write_text(SCRIPT, encoding="utf-8")
        for name in ("claude", "codex"):
            if os.name == "nt":  # a .cmd shim, like npm installs
                (self.root / "bin" / f"{name}.cmd").write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
            else:
                shim = self.root / "bin" / name
                shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
                shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
        self.record = self.root / "record.jsonl"
        self.record.write_text("", encoding="utf-8")
        self.workdir = self.root / "work dir"
        self.workdir.mkdir()
        env = {"PATH": str(self.root / "bin") + os.pathsep + os.environ.get("PATH", ""),
               "SCRIPTED_CLI_PLAN": str(self.root / "plan.json"), "HOME": str(self.root / "home"),
               "USERPROFILE": str(self.root / "home")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(backends.reset_stop)

    def plan(self, *outputs, version=NEW_CLAUDE, reject=(), **extra):
        plan = {"record": str(self.record), "outputs": list(outputs), "version": version, "reject": list(reject),
                **extra}
        (self.root / "plan.json").write_text(json.dumps(plan), encoding="utf-8")

    def calls(self, versions=False):
        """The argument lists of the model calls so far (`versions`: of the --version calls)."""
        every = [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines()]
        return [args for args in every if (args == ["--version"]) == versions]

    def backend(self, kind="claude", budget=None, **overrides):
        path = self.root / "backend.json"
        path.write_text(json.dumps({kind: {"retry_wait": 0, **overrides}}), encoding="utf-8")
        return make_backend(kind, config_path=path, budget=budget)


class DetectTest(ScriptedCLITestCase):
    def test_the_version_is_read_once_and_the_agent_arguments_follow_it(self):
        self.plan(OK)
        backend = self.backend()
        self.assertIsNone(backend.cli.version)
        self.assertEqual(backend.detect().version, (2, 1, 325))
        backend.detect()
        backend.run_agent("task", "skills", self.workdir)
        self.assertEqual(len(self.calls(versions=True)), 1)
        args = self.calls()[0]
        denied = args[args.index("--disallowedTools") + 1]
        self.assertTrue(denied.startswith("WebFetch,WebSearch,"))
        self.assertIn("CronCreate", denied)
        self.assertIn("--append-system-prompt-file", args)
        self.assertNotIn("--max-budget-usd", args)  # no budget, no cap

    def test_without_detect_the_arguments_are_those_of_0_11(self):
        self.plan(OK)
        self.backend().run_agent("task", None, self.workdir)
        self.assertEqual(self.calls(), [list(backends.DEFAULTS["claude"]["agent_args"])])
        self.assertEqual(self.calls(versions=True), [])

    def test_an_unreadable_version_changes_nothing(self):
        for version in ("Python 3.13.5", ""):
            self.record.write_text("", encoding="utf-8")
            self.plan(OK, version=version)
            backend = self.backend()
            self.assertIsNone(backend.detect().version)
            backend.complete("x")
            self.assertEqual(self.calls(), [list(backends.DEFAULTS["claude"]["complete_args"])])
        missing = self.backend(command="no-such-cli")
        self.assertIsNone(missing.detect().version)  # nothing to ask; the call itself reports the missing command

    def test_a_budgeted_call_may_spend_only_what_is_left_today(self):
        self.plan(OK)
        budget = Budget(self.root / "spend.json", 1.0)
        budget.add(0.25)
        backend = self.backend(budget=budget)
        backend.complete("x")  # version unknown: the cap needs a CLI known to have it
        backend.detect()
        backend.complete("x")
        first, second = self.calls()
        self.assertNotIn("--max-budget-usd", first)
        self.assertEqual(second[-2:], ["--max-budget-usd", "0.50"])  # 1.00 - 0.25 - the first call's 0.25
        shared = Budget(self.root / "total.json", 0.6)
        capped = self.backend(budget=Budget(self.root / "other.json", 5.0, shared))
        capped.detect()
        capped.complete("x")
        self.assertEqual(self.calls()[-1][-2:], ["--max-budget-usd", "0.60"])  # the nearer limit counts

    def test_check_shows_the_version_and_the_arguments(self):
        self.plan(OK)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["check", "--no-call"])
        self.assertEqual(code, 0)
        self.assertIn("version: claude 2.1.325", out.getvalue())
        self.assertIn("agent arguments (chosen for this version)", out.getvalue())
        self.assertEqual(self.calls(), [])  # --no-call: the model is not called

    def test_check_never_shows_arguments_from_a_config_or_what_a_wrapper_printed(self):
        """claude's --settings takes inline JSON with env vars (gateway keys); check output gets pasted around."""
        secret = "sk-gateway-DO-NOT-PRINT"
        settings = json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": secret}})
        self.plan(OK, version=f"wrapper banner {secret}")
        path = self.root / "backend.json"
        path.write_text(json.dumps({"claude": {"agent_args": DOC_AGENT_ARGS + ["--settings", settings]}}),
                        encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["check", "--no-call", "--backend-config", str(path)])
        self.assertEqual(code, 0)
        self.assertNotIn(secret, out.getvalue() + err.getvalue())
        self.assertIn("agent arguments: set by the backend config, used as written (not shown)", out.getvalue())
        self.assertIn("complete arguments (defaults): -p --safe-mode", out.getvalue())  # the defaults are shown
        self.assertIn("version: claude (version unknown)", out.getvalue())

    def test_only_a_version_command_that_succeeded_counts(self):
        self.plan(OK, version=NEW_CLAUDE, version_exit=1)  # a wrapper that prints a version and fails
        self.assertIsNone(self.backend().detect().version)
        self.plan(OK, version="", version_stderr=NEW_CLAUDE + "\n")  # the version on stderr alone
        self.assertEqual(self.backend().detect().version, (2, 1, 325))
        self.plan(OK, version=NEW_CLAUDE, version_stderr="warning: an old Node.js\n")  # a warning on the other one
        self.assertEqual(self.backend().detect().version, (2, 1, 325))

    def test_a_claude_without_safe_mode_is_refused_before_any_call(self):
        """0.11.0 stopped at `unknown option '--safe-mode'`; a newer wikiskill may not run it with the user's
        hooks and MCP servers instead."""
        self.plan(OK, version=OLD_CLAUDE)
        backend = self.backend()
        backend.detect()
        for call in (lambda: backend.complete("x"), lambda: backend.run_agent("task", None, self.workdir)):
            with self.assertRaises(BackendError) as caught:
                call()
            self.assertEqual((caught.exception.kind, caught.exception.fatal), ("old_version", True))
            self.assertIn("--safe-mode", str(caught.exception))
            self.assertIn("update `claude`", str(caught.exception))
            self.assertIn("backend config", str(caught.exception))
        self.assertEqual(self.calls(), [])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["check", "--no-call"])
        self.assertEqual(code, cli.EXIT_CONFIG)
        self.assertIn("agent arguments: none for this version", out.getvalue())
        self.assertIn("update `claude`", err.getvalue())
        # arguments the user wrote for that version are theirs to choose
        pinned = self.backend(complete_args=["-p", "--output-format", "json"], agent_args=["-p"])
        pinned.detect()
        self.assertIsNone(pinned.unsupported())
        self.assertEqual(pinned.complete("x"), "OK")

    def test_a_cost_cap_is_rounded_down_and_too_little_left_stops_before_the_call(self):
        self.plan(OK)
        budget = Budget(self.root / "spend.json", 1.0)
        budget.add(0.701)
        backend = self.backend(budget=budget)
        backend.detect()
        backend.complete("x")
        self.assertEqual(self.calls()[-1][-2:], ["--max-budget-usd", "0.29"])  # 0.299 left: never rounded up
        budget.add(0.046)  # 0.004 left after the call's 0.25: less than the smallest cap
        with self.assertRaises(BudgetExceeded) as caught:
            backend.complete("x")
        self.assertIn("less than $0.01 is left", str(caught.exception))
        self.assertEqual(len(self.calls()), 1)
        # just below and above one cent: 0.12.0 launched the first with --max-budget-usd 0.01
        below = self.backend(budget=Budget(self.root / "below.json", 0.009999999))
        below.detect()
        with self.assertRaises(BudgetExceeded):
            below.complete("x")
        self.assertEqual(len(self.calls()), 1)
        above = self.backend(budget=Budget(self.root / "above.json", 0.019999999))
        above.detect()
        above.complete("x")
        self.assertEqual(self.calls()[-1][-2:], ["--max-budget-usd", "0.01"])


class PinnedConfigTest(ScriptedCLITestCase):
    def test_an_argument_key_in_a_config_file_must_hold_a_list(self):
        """null would silently mean the automatic arguments, with bypassPermissions; left out, it does."""
        self.plan(OK)
        path = self.root / "backend.json"
        secret = "--settings {\"env\": {\"ANTHROPIC_AUTH_TOKEN\": \"sk-DO-NOT-PRINT\"}}"
        for value, found in ((None, "not null"), (secret, "not a str"), ({"a": 1}, "not a dict")):
            path.write_text(json.dumps({"claude": {"agent_args": value}}), encoding="utf-8")
            with self.assertRaises(ConfigError) as caught:
                make_backend("claude", config_path=path)
            self.assertIn(f"agent_args in a backend config must be a list of arguments, {found}", str(caught.exception))
            self.assertNotIn("sk-DO-NOT-PRINT", str(caught.exception))
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["check", "--no-call", "--backend-config", str(path)])
            self.assertEqual(code, cli.EXIT_CONFIG)
            self.assertNotIn("bypassPermissions", out.getvalue())
        path.write_text(json.dumps({"claude": {"timeout": 60}}), encoding="utf-8")  # left out: chosen per version
        self.assertEqual(make_backend("claude", config_path=path).config.pinned, frozenset())
        self.assertEqual(BackendConfig("claude", "claude", agent_args=None).pinned, frozenset())  # Python: omitted
        path.write_text(json.dumps({"claude": {"agent_args": []}}), encoding="utf-8")  # a list, even empty: pinned
        self.assertEqual(make_backend("claude", config_path=path).config.pinned, frozenset({"agent"}))

    def test_arguments_written_in_a_config_file_are_used_as_written(self):
        self.plan(OK)
        budget = Budget(self.root / "spend.json", 1.0)
        backend = self.backend(budget=budget, agent_args=DOC_AGENT_ARGS, timeout=3600)
        backend.detect()
        backend.run_agent("task", "skills", self.workdir)
        args = self.calls()[0]
        self.assertEqual(args[:len(DOC_AGENT_ARGS)], DOC_AGENT_ARGS)
        self.assertEqual(args[len(DOC_AGENT_ARGS)], "--append-system-prompt-file")
        self.assertEqual(len(args), len(DOC_AGENT_ARGS) + 2)  # nothing else: no cap, no extra denied tools
        self.assertEqual(backend.config.timeout, 3600)
        backend.complete("x")  # the mode the file did not write is still chosen for the version
        self.assertIn("--max-budget-usd", self.calls()[1])
        shown = "\n".join(backend.describe())
        self.assertIn("agent arguments: set by the backend config, used as written (not shown)", shown)
        self.assertNotIn("acceptEdits", shown)
        self.assertIn("complete arguments (chosen for this version)", shown)

    def test_arguments_a_python_caller_gives_are_used_as_written_as_in_0_11(self):
        self.plan(OK)
        lower = tuple(a if a != "bypassPermissions" else "acceptEdits"
                      for a in backends.DEFAULTS["claude"]["agent_args"])
        config = BackendConfig("claude", "claude", agent_args=lower, retry_wait=0)
        self.assertEqual(config.pinned, frozenset({"agent"}))
        self.assertEqual(config.complete_args, tuple(backends.DEFAULTS["claude"]["complete_args"]))
        backend = ClaudeBackend(config)
        backend.detect()
        backend.run_agent("task", None, self.workdir)
        self.assertEqual(self.calls()[0], list(lower))  # not replaced by bypassPermissions
        self.assertEqual(BackendConfig("claude", "claude").pinned, frozenset())  # nothing given: chosen
        self.assertEqual(BackendConfig("claude", "claude", complete_args=["-p"]).complete_args, ("-p",))
        self.assertEqual(backends.load_backend_config("claude").pinned, frozenset())
        auto = backends.load_backend_config("claude")  # changed later, as 0.11.0 callers could
        self.assertEqual(replace(auto, agent_args=lower).pinned, frozenset({"agent"}))
        self.assertEqual(replace(auto, retries=0).pinned, frozenset())  # other fields do not pin
        self.assertEqual(replace(config, retries=0).pinned, frozenset({"agent"}))

    def test_retries_must_be_a_whole_number_of_zero_or_more(self):
        for bad in (-1, 1.5, True, "2", None):
            with self.assertRaises(ConfigError, msg=repr(bad)):
                self.backend(retries=bad)
            with self.assertRaises(ConfigError, msg=repr(bad)):
                BackendConfig("claude", "claude", retries=bad)
        self.plan({"stdout": "", "exit": 1})
        with self.assertRaises(BackendError):
            self.backend(retries=0).complete("x")
        self.assertEqual(len(self.calls()), 1)  # 0 retries: one call

    def test_the_other_config_keys_do_not_pin(self):
        self.plan(OK)
        backend = self.backend(command="claude", retries=1, timeout=60, model_flag="--model")
        self.assertEqual(backend.config.pinned, frozenset())
        with self.assertRaises(backends.ConfigError):  # not a key of the file format
            self.backend(pinned=["agent"])

    def test_a_rejected_pinned_argument_names_the_config_file(self):
        self.plan(OK, reject=["--safe-mode"], version=OLD_CLAUDE)
        backend = self.backend(complete_args=list(backends.DEFAULTS["claude"]["complete_args"]), retries=2)
        with self.assertRaises(BackendError) as caught:
            backend.complete("x")
        self.assertEqual(caught.exception.kind, "bad_option")
        self.assertIn("unknown option '--safe-mode'", str(caught.exception))
        self.assertIn("backend config", str(caught.exception))
        self.assertEqual(len(self.calls()), 1)  # not retried: the same arguments would be rejected again


class FailureKindTest(ScriptedCLITestCase):
    def test_a_rejected_argument_looks_up_the_version_and_an_old_one_stops_with_advice(self):
        self.plan(OK, reject=["--safe-mode"], version=OLD_CLAUDE)
        backend = self.backend(retries=2)  # nobody called detect(), as a library user might
        with self.assertRaises(BackendError) as caught:
            backend.complete("x")
        self.assertEqual(caught.exception.kind, "old_version")
        self.assertIn("update `claude`", str(caught.exception))
        self.assertEqual(len(self.calls()), 1)  # never run again without --safe-mode
        self.assertEqual(len(self.calls(versions=True)), 1)
        self.assertEqual(backend.cli.version, (2, 1, 100))

    def test_a_rejected_argument_that_another_version_takes_is_tried_once_more(self):
        self.plan(OK, reject=["--made-up-flag"])
        backend = self.backend(retries=0)
        with mock.patch.object(backends.agent_cli, "base_args",
                               lambda kind, mode, info=None: ("-p", "--output-format", "json")
                               + (("--made-up-flag",) if info is None or info.version is None else ())):
            self.assertEqual(backend.complete("x"), "OK")
        first, second = self.calls()
        self.assertIn("--made-up-flag", first)
        self.assertNotIn("--made-up-flag", second)

    def test_a_banner_on_stdout_does_not_hide_a_rejected_argument_on_stderr(self):
        self.plan(OK, reject=["--no-session-persistence"], banner="Welcome to the company wrapper v3\n")
        backend = self.backend(retries=2)
        backend.detect()
        with self.assertRaises(BackendError) as caught:
            backend.complete("x")
        self.assertEqual(caught.exception.kind, "bad_option")
        self.assertIn("unknown option '--no-session-persistence'", str(caught.exception))
        self.assertEqual(len(self.calls()), 1)  # 0.12.0 before this fix: `incomplete`, 3 calls

    def test_a_pinned_secret_a_wrapper_echoes_on_stderr_is_never_shown(self):
        """Regression of 0.12.0: the stderr fallback forwarded a wrapper's echo of --settings to `check`."""
        token = "sk-gateway-DUMMY-0123456789"
        settings = json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": token, "ANTHROPIC_BASE_URL": "https://gw.example"}})
        complete_args = list(backends.DEFAULTS["claude"]["complete_args"]) + ["--settings", settings]
        path = self.root / "backend.json"
        path.write_text(json.dumps({"claude": {"retry_wait": 0, "retries": 1, "complete_args": complete_args}}),
                        encoding="utf-8")
        echoes = {  # an option it rejects (stops), something it does not explain (retried), its argv as JSON
            "bad_option": f"error: unknown option '--settings' (given {settings})\n",
            "unknown": f"wrapper: claude failed; ran: claude -p --settings {settings}\n",
            "escaped": f"wrapper: argv={json.dumps(['--settings', settings])} ANTHROPIC_AUTH_TOKEN={token}\n",
        }
        for name, stderr in echoes.items():
            self.record.write_text("", encoding="utf-8")
            self.plan({"stdout": "Welcome to the company wrapper v3\n", "stderr": stderr, "exit": 1})
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                    self.assertLogs("wikiskill.backends", "DEBUG") as logs:
                backends.log.debug("start")  # assertLogs needs one record when nothing is retried
                code = cli.main(["check", "--backend-config", str(path)])
            shown = out.getvalue() + err.getvalue() + "\n".join(logs.output)
            self.assertEqual(code, cli.EXIT_ERROR, name)
            self.assertNotIn(token, shown, name)
            self.assertNotIn("DUMMY-0123", shown, name)
            self.assertIn("[hidden]", err.getvalue(), name)
            self.assertIn("--settings", err.getvalue(), name)  # the safe part of the diagnostic stays
            self.assertEqual(len(self.calls()), 1 if name == "bad_option" else 2, name)  # the kind is kept
        self.plan({"stdout": "", "stderr": echoes["bad_option"], "exit": 1})
        backend = make_backend("claude", config_path=path)
        with self.assertRaises(BackendError) as caught:
            backend.complete("x")
        self.assertEqual(caught.exception.kind, "bad_option")
        self.assertNotIn(token, str(caught.exception))

    def test_redacting_keeps_ordinary_diagnostics_readable(self):
        values = backends.secret_values(DOC_AGENT_ARGS + ["--settings={\"apiKeyHelper\": \"/opt/get-key.sh\"}"])
        self.assertIn("/opt/get-key.sh", values)
        self.assertNotIn("--settings", values)
        self.assertNotIn("stream-json", values)  # a word of the automatic arguments
        for said in ("Invalid API key · Please run /login", "OAuth token has expired", "error: unknown option "
                     "'--safe-mode'", "API Error: 429 rate limit; input_tokens: 5", "5-hour limit reached ∙ resets 11am"):
            self.assertEqual(backends.redact(said, values), said)
        self.assertEqual(backends.redact("ANTHROPIC_API_KEY=abc123456789 failed"), "ANTHROPIC_API_KEY=[hidden] failed")
        self.assertEqual(backends.redact("header Authorization: Bearer abcdefghijk"), "header Authorization: [hidden]")
        self.assertEqual(backends.redact("key sk-ant-api03-abcdefgh"), "key [hidden]")
        # cut by a message limit at either end, or written as repr() writes it
        self.assertEqual(backends.redact("non-JSON output: 'Welcome abcdefghijkl", ("abcdefghijklmnop",)),
                         "non-JSON output: 'Welcome [hidden]")
        self.assertEqual(backends.redact("ijklmnop' for '--settings'", ("abcdefghijklmnop",)),
                         "[hidden]' for '--settings'")
        leaf = "it's \"x\" abcdefgh"  # both quotes: repr() escapes one of them
        values = backends.secret_values(["--settings", json.dumps({"a": leaf})])
        self.assertEqual(backends.redact(f"claude returned non-JSON output: {leaf!r}", values),
                         "claude returned non-JSON output: '[hidden]'")

    def run_check(self, path, kind="claude"):
        """Ordinary `check` (one model call): (exit code, everything it showed, stderr alone)."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                self.assertLogs("wikiskill.backends", "DEBUG") as logs:
            backends.log.debug("start")  # assertLogs needs one record when nothing is retried
            code = cli.main(["check", "--backend", kind, "--backend-config", str(path)])
        return code, out.getvalue() + err.getvalue() + "\n".join(logs.output), err.getvalue()

    def test_a_parsed_override_or_a_basic_credential_a_wrapper_echoes_is_never_shown(self):
        """Second re-review of 0.12.0: codex -c key="value" echoed as the bare parsed value, and Basic auth."""
        token = "gw-DUMMY-cred-0123456789abcdef"
        literal = "lit-DUMMY-cred-9876543210"
        override = f'model_providers.gw.experimental_bearer_token="{token}"'
        complete_args = list(backends.DEFAULTS["codex"]["complete_args"]) + [
            "-c", override, "-c", f"model_providers.gw.query_params.key='{literal}'"]
        path = self.root / "backend.json"
        path.write_text(json.dumps({"codex": {"retry_wait": 0, "retries": 0, "complete_args": complete_args}}),
                        encoding="utf-8")
        encoded = "Z3c6RFVNTVktcGFzcy0wMTIzNDU2Nzg5"  # base64 of a dummy user:password
        echoes = {
            "parsed": f'Error: failed to apply config override: unexpected value "{token}" for model_providers.gw\n',
            "literal": f"Error: query param rejected: {literal}\n",
            "basic": f"gateway: 407 from proxy, sent Authorization: Basic {encoded}\n",
        }
        for name, stderr in echoes.items():
            self.record.write_text("", encoding="utf-8")
            self.plan({"stdout": "", "stderr": stderr, "exit": 1}, version="codex-cli 0.172.0")
            code, shown, err = self.run_check(path, "codex")
            self.assertEqual(code, cli.EXIT_ERROR, name)
            for value in (token, literal, encoded, "DUMMY-cred", encoded[:12]):
                self.assertNotIn(value, shown, name)
            self.assertIn("[hidden]", err, name)
        self.assertIn("unexpected value", backends.redact(echoes["parsed"], backends.secret_values(complete_args)))

    def test_a_toml_override_is_read_as_toml_before_its_value_is_hidden(self):
        """Third re-review of 0.12.0: a \\U escape, a quoted key with a space and a multi-line literal string
        hid the value codex parses, so a wrapper that echoed it showed it in `check` and in the retry warning."""
        overrides = {  # the -c override and the value a TOML parser (codex, tomllib) reads from it
            r'model_providers.gw.experimental_bearer_token="GW-fake-\U00000072eview-0789"': "GW-fake-review-0789",
            'model_providers."my gw".experimental_bearer_token="GW-fake-spaced-0789"': "GW-fake-spaced-0789",
            "model_providers.gw.query_params.key='''\nGW-fake-multiline-0789'''": "GW-fake-multiline-0789",
            # fourth re-review: quotes in a comment are not string delimiters, so the element stays collected
            'mcp_servers.gw.args=[\n # triple quote (\"\"\") and double quote (\") examples\n'
            ' "gw-DUMMY-comment-0123456789",\n # triple quote (\"\"\") and double quote (\") examples\n]':
                "gw-DUMMY-comment-0123456789",
        }
        complete_args = list(backends.DEFAULTS["codex"]["complete_args"])
        for override in overrides:
            complete_args += ["-c", override]
        path = self.root / "backend.json"
        path.write_text(json.dumps({"codex": {"retry_wait": 0, "retries": 1, "complete_args": complete_args}}),
                        encoding="utf-8")
        for parsed in overrides.values():
            self.record.write_text("", encoding="utf-8")
            self.plan({"stdout": "", "stderr": f"Error: unexpected value {parsed} (expected a table)\n", "exit": 1},
                      version="codex-cli 0.172.0")
            code, shown, err = self.run_check(path, "codex")
            self.assertEqual(code, cli.EXIT_ERROR, parsed)
            self.assertEqual(len(self.calls()), 2, parsed)  # one retry, so one retry warning
            retried = [line for line in shown.splitlines() if "attempt 1/2" in line]
            self.assertEqual(len(retried), 1, parsed)
            self.assertIn("unexpected value [hidden] (expected a table)", retried[0])
            self.assertIn("unexpected value [hidden] (expected a table)", err)
            for piece in (parsed, parsed[3:], "fake-review", "fake-spaced", "fake-multiline", "DUMMY-comment"):
                self.assertNotIn(piece, shown, parsed)

    @unittest.skipUnless(tomllib, "tomllib arrived in Python 3.11")
    def test_every_string_a_toml_parser_reads_from_an_override_is_hidden(self):
        """The strings of a pinned override are the ones tomllib reads, in each TOML string form."""
        def strings(data):
            items = data.values() if isinstance(data, dict) else data if isinstance(data, list) else ()
            return [data] if isinstance(data, str) else [text for item in items for text in strings(item)]
        values = [r'"GW-fake-\U00000072eview-0789"', r'"tab\there\u00e9 \\ \"quoted\" \b\f\r"',
                  "'''\nmulti-line literal'''", "'''\r\nmulti-line literal, CRLF'''", '"""\nbasic \\\n   joined"""',
                  "'''CRLF\r\ninside literal'''", '"""CRLF\r\ninside basic \\\r\n  joined"""',
                  "'''ends in quotes'''''", '"""ends in "quotes"""""', "'C:\\literal\\path'",
                  '["first in array", {inline = "second in table"}]', '"""\n  keeps \\t "spaces" """',
                  # comments outside strings: their quotes delimit nothing; a # inside a string is no comment
                  '[\n # triple quote (\"\"\") and double quote (\") examples\n "gw-DUMMY-comment-0123456789",\n'
                  ' # triple quote (\"\"\") and double quote (\") examples\n]',
                  "[ # it's '''here\n 'between comments', # and \"\"\"there\n \"after the comments\" ]",
                  '"has # inside a string"', "'''# not a comment\n'''"]
        for value in values:
            wanted = [text for text in strings(tomllib.loads(f"_x_ = {value}")["_x_"]) if len(text) >= 8]
            self.assertTrue(wanted, value)
            for key in ("a.b", 'a."my gw".c', " a . 'x y' . c "):
                override = f"{key}={value}"
                found = backends.secret_values(["-c", override])
                for text in wanted:
                    self.assertIn(text, found, override)
                    self.assertEqual(backends.redact(f"rejected {text} here", found), "rejected [hidden] here",
                                     override)

    def test_a_message_that_is_only_a_cut_piece_of_a_pinned_value_is_hidden(self):
        """The whole 500-character diagnostic was a prefix of a long pinned value (second re-review of 0.12.0)."""
        token, block = "", "seed"
        while len(token) < 600:  # no repeats, so no shorter cut of it matches by chance
            block = hashlib.sha256(block.encode()).hexdigest()
            token += block
        settings = json.dumps({"env": {"ANTHROPIC_CUSTOM_HEADERS": token}})
        complete_args = list(backends.DEFAULTS["claude"]["complete_args"]) + ["--settings", settings]
        path = self.root / "backend.json"
        path.write_text(json.dumps({"claude": {"retry_wait": 0, "retries": 0, "complete_args": complete_args}}),
                        encoding="utf-8")
        failed = {"type": "result", "subtype": "error_during_execution", "is_error": True, "result": token}
        self.plan({"stdout": json.dumps(failed), "exit": 1})
        code, shown, err = self.run_check(path)
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertNotIn(token[:40], shown)
        self.assertNotIn(token[200:240], shown)
        self.assertIn("[hidden]", err)
        values = backends.secret_values(complete_args)
        for cut in (token[:500], token[-300:], token[:4]):
            self.assertEqual(backends.redact(cut, values), "[hidden]", len(cut))
        self.assertEqual(backends.redact(token[:3], values), token[:3])  # too short to say anything

    def test_redacting_keeps_reasons_and_endpoints_readable(self):
        """Second re-review of 0.12.0: `OAuth token: expired` became `OAuth token: [hidden]`."""
        endpoint = "https://gateway.example.internal:8443"
        settings = json.dumps({"apiKeyHelper": "/opt/get-key.sh", "env": {"ANTHROPIC_BASE_URL": endpoint}})
        values = backends.secret_values(["--settings", settings])
        self.assertNotIn(endpoint, values)  # where the gateway is says nothing about who may use it
        self.assertNotIn("apiKeyHelper", values)  # a key name of the JSON, not a value
        for said in ("OAuth token: expired", "OAuth token: expired · Please run /login", "api_key: invalid",
                     "credentials: missing", "Authorization: Basic", "password=required",
                     f"API Error: Unable to connect to API ({endpoint}): ECONNREFUSED"):
            self.assertEqual(backends.redact(said, values), said)
        self.assertEqual(backends.redact("token: 3f9a77c01b2e"), "token: [hidden]")  # a value, not a reason
        for value in ("AbCdEfGhIjKlMnOpQr", "letmein", "abcdefgh"):  # a letters-only value is still a value
            self.assertEqual(backends.redact(f"password: {value}"), "password: [hidden]", value)
            self.assertEqual(backends.redact(f"api_key={value} failed"), "api_key=[hidden] failed", value)
        self.assertEqual(backends.redact("Authorization: Basic dXNlcjpwYXNzd29yZA=="), "Authorization: [hidden]")
        self.assertEqual(backends.redact("proxy wants basic dXNlcjpwYXNzd29yZA=="), "proxy wants [hidden]")
        path = endpoint + "/services/T000/B000/XXXXXXXX"  # a path may itself be the secret (a webhook)
        self.assertIn(path, backends.secret_values(["--settings", json.dumps({"env": {"HOOK": path}})]))

    def test_a_failure_the_output_names_comes_before_stderr(self):
        mixed = {"stdout": json.dumps(CLAUDE_AUTH_RESULT), "stderr": "error: unknown option '--x'\n", "exit": 1}
        self.plan(mixed)
        with self.assertRaises(BackendError) as caught:
            self.backend(retries=2).complete("x")
        self.assertEqual(caught.exception.kind, "auth")
        self.assertEqual(len(self.calls()), 1)
        self.record.write_text("", encoding="utf-8")
        self.plan({"stdout": "loading...\n", "stderr": "Not logged in · Please run /login\n", "exit": 1})
        with self.assertRaises(BackendError) as caught:
            self.backend(retries=2).run_agent("task", None, self.workdir)
        self.assertEqual(caught.exception.kind, "auth")
        self.assertEqual(len(self.calls()), 1)
        self.record.write_text("", encoding="utf-8")
        self.plan({"stdout": "loading...\n", "stderr": "something odd\n", "exit": 1}, OK)
        self.assertEqual(self.backend(retries=1).complete("x"), "OK")  # unknown: retried as before

    def test_an_argument_the_detected_version_rejects_stops_with_advice(self):
        self.plan(OK, reject=["--no-session-persistence"])
        backend = self.backend(retries=2)
        backend.detect()
        with self.assertRaises(BackendError) as caught:
            backend.complete("x")
        self.assertTrue(caught.exception.fatal)
        self.assertIn("docs/CONFIGURATION.md", str(caught.exception))
        self.assertEqual(len(self.calls()), 1)

    def test_not_logged_in_stops_at_once_and_says_what_to_do(self):
        self.plan(AUTH)
        backend = self.backend(retries=2, retry_wait=30)
        with self.assertRaises(BackendError) as caught:
            backend.complete("x")
        self.assertEqual((caught.exception.kind, caught.exception.fatal), ("auth", True))
        self.assertIn("Not logged in", str(caught.exception))
        self.assertIn("log in", str(caught.exception))
        with self.assertRaises(BackendError):  # not an AgentResult: no other task could do better
            backend.run_agent("task", None, self.workdir)
        self.assertEqual(len(self.calls()), 2)  # one call each, no retries, no 30 s waits

    def test_a_rollout_stops_at_the_first_login_failure(self):
        self.plan(AUTH)
        (self.root / "files").mkdir()
        suite = Suite("s", self.root, "d", "{skill_section}", {"type": "exact"}, 1.0, False, self.root / "t",
                      self.root / "files", ())
        tasks = [Task(f"t{i}", "train", "q", answer="1") for i in range(5)]
        with self.assertRaises(BackendError) as caught:
            run_tasks(self.backend(retries=2), suite, tasks, [], self.root / "stage", workers=1)
        self.assertEqual(caught.exception.kind, "auth")
        self.assertEqual(len(self.calls()), 1)  # 0.11.0 made 15 calls here and reported an outage

    def test_no_queued_task_starts_after_the_first_failure(self):
        """Synchronized: the parent is slow to notice, the task already running finishes, nothing new starts."""
        (self.root / "files").mkdir()
        suite = Suite("s", self.root, "d", "{skill_section}", {"type": "exact"}, 1.0, False, self.root / "t",
                      self.root / "files", ())
        tasks = [Task(f"t{i}", "train", "q", answer="1") for i in range(6)]
        started, lock = [], threading.Lock()
        in_flight = threading.Event()

        class Agent:
            name = "scripted"

            def run_agent(self, prompt, system, cwd):
                with lock:
                    task = f"t{len(started)}"
                    started.append(task)
                if task == "t0":
                    in_flight.wait(5)  # t1 is running when t0 fails
                    raise BackendError("Not logged in", "auth")
                in_flight.set()
                backends._STOP.wait(5)  # finishes only after the failing worker said stop
                return AgentResult("<answer>1</answer>", "", ok=True)

        def slow_parent(futures, **kwargs):  # the parent sees nothing until every worker is idle
            wait(futures, return_when=ALL_COMPLETED)
            return wait(futures, **kwargs)

        with mock.patch("wikiskill.rollout.wait", slow_parent), self.assertRaises(BackendError) as caught:
            run_tasks(Agent(), suite, tasks, [], self.root / "stage", workers=2)
        self.assertEqual(caught.exception.kind, "auth")  # the first failure, not what it caused elsewhere
        self.assertEqual(sorted(started), ["t0", "t1"])  # 0.12.0 before this fix started all six here

    def test_the_cli_gate_closes_before_other_workers_can_see_the_stop(self):
        """Else a worker past its own check could start a CLI between the two signals (review of 0.12.0)."""
        (self.root / "files").mkdir()
        suite = Suite("s", self.root, "d", "{skill_section}", {"type": "exact"}, 1.0, False, self.root / "t",
                      self.root / "files", ())
        seen = []

        class Agent:
            name = "scripted"

            def run_agent(self, prompt, system, cwd):
                raise BackendError("Not logged in", "auth")

        def refuse(real=backends.refuse_new_runs):
            seen.append(sys._getframe(1).f_locals["stop"].is_set())  # the worker's stop, as siblings see it
            real()

        with mock.patch("wikiskill.rollout.refuse_new_runs", refuse), self.assertRaises(BackendError):
            run_tasks(Agent(), suite, [Task("t0", "train", "q", answer="1")], [], self.root / "stage", workers=1)
        self.assertEqual(seen, [False])
        with self.assertRaises(backends.StoppedError):  # and the gate is closed
            backends.run_process([sys.executable, "-c", "pass"], "", self.root, 10)

    def test_the_first_failure_survives_a_sibling_the_closed_gate_refuses(self):
        """Second re-review of 0.12.0: a sibling's StoppedError replaced the usage limit, so `improve` did not
        pause. Synchronized: the sibling starts its CLI right after the gate closed, before the first worker
        could record its failure in the old order."""
        (self.root / "files").mkdir()
        suite = Suite("s", self.root, "d", "{skill_section}", {"type": "exact"}, 1.0, False, self.root / "t",
                      self.root / "files", ())
        gate_closed = threading.Event()

        class Agent:
            name = "scripted"

            def run_agent(self, prompt, system, cwd):
                if "q0" in prompt:
                    raise UsageLimitReached("the usage limit of `codex` is reached")
                gate_closed.wait(5)
                backends.run_process([sys.executable, "-c", "pass"], "", cwd, 10)  # refused: StoppedError
                return AgentResult("<answer>1</answer>", "", ok=True)

        def refuse(real=backends.refuse_new_runs):
            real()
            if not gate_closed.is_set():  # the first worker: give the sibling every chance to record first
                gate_closed.set()
                sys._getframe(1).f_locals["stop"].wait(1)

        tasks = [Task("t0", "train", "q0", answer="1"), Task("t1", "train", "q1", answer="1")]
        with mock.patch("wikiskill.rollout.refuse_new_runs", refuse), self.assertRaises(BudgetExceeded) as caught:
            run_tasks(Agent(), suite, tasks, [], self.root / "stage", workers=2)
        self.assertIsInstance(caught.exception, UsageLimitReached)  # what `improve` pauses on

    def test_a_usage_limit_stops_like_a_spent_budget_and_is_not_counted(self):
        self.plan({"stdout": lines(CODEX_LIMIT_STREAM), "exit": 1}, version="codex-cli 0.169.0")
        budget = Budget(self.root / "spend.json", 1.0)
        budget.start_run()
        backend = self.backend("codex", budget=budget, retries=2, retry_wait=30)
        with self.assertRaises(UsageLimitReached) as caught:
            backend.complete("x")
        self.assertIsInstance(caught.exception, BudgetExceeded)  # `improve` pauses and resumes later
        self.assertIn("try again at 4:26 AM", str(caught.exception))
        with self.assertRaises(UsageLimitReached):
            backend.run_agent("task", None, self.workdir)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(budget.today()["unpriced_calls"], 0)  # the model did no work
        self.assertIsNone(budget.blocked())  # so tomorrow's one run a day is not used up either

    def test_codex_spend_caps_stop_and_a_short_429_is_retried(self):
        self.plan({"stdout": lines(turn_failed("Your workspace is out of credits. Add credits to continue.")),
                   "exit": 1}, version="codex-cli 0.172.0")
        with self.assertRaises(BackendError) as caught:
            self.backend("codex", retries=2).complete("x")
        self.assertEqual(caught.exception.kind, "billing")
        self.assertNotIsInstance(caught.exception, BudgetExceeded)  # not a pause that resumes by itself
        self.assertEqual(len(self.calls()), 1)
        self.record.write_text("", encoding="utf-8")
        self.plan({"stdout": lines(turn_failed("429 rate limit reached")), "exit": 1}, CODEX_OK,
                  version="codex-cli 0.172.0")
        self.assertEqual(self.backend("codex", retries=1).complete("x"), "OK")
        self.assertEqual(len(self.calls()), 2)

    def test_a_usage_limit_on_stderr_alone_is_recognised_too(self):
        self.plan({"stderr": "Claude AI usage limit reached\n", "exit": 1})
        with self.assertRaises(UsageLimitReached):
            self.backend(retries=2, retry_wait=30).complete("x")
        self.assertEqual(len(self.calls()), 1)

    def test_a_named_claude_session_limit_pauses_whatever_rate_limit_metadata_follows_it(self):
        """Fourth re-review of 0.12.0: `rate_limit` in the metadata made the session limit a retried 429."""
        for message in ("You've hit your session limit · resets 1pm (Europe/Berlin) (error type rate_limit, "
                        "HTTP 429, request id req_011CDUMMY)",
                        "You've hit your Opus limit · resets 1pm (Europe/Berlin) (error type rate_limit, HTTP 429)"):
            self.record.write_text("", encoding="utf-8")
            failed = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                      "result": message, "api_error_status": 429}
            events = [{"type": "assistant", "error": "rate_limit", "message": {"content": []}}, failed]
            self.plan({"stdout": json.dumps(failed), "exit": 1}, OK)
            with self.assertRaises(UsageLimitReached):  # `improve` pauses
                self.backend(retries=1).complete("x")
            self.assertEqual(len(self.calls()), 1, message)
            self.record.write_text("", encoding="utf-8")
            self.plan({"stdout": lines(events), "exit": 1}, OK)
            with self.assertRaises(UsageLimitReached):
                self.backend(retries=1).run_agent("task", None, self.workdir)
            self.assertEqual(len(self.calls()), 1, message)

    def test_a_short_rate_limit_is_retried(self):
        busy = dict(CLAUDE_AUTH_RESULT, result="API Error: 429 Too many requests", api_error_status=429)
        self.plan({"stdout": json.dumps(busy), "exit": 1}, OK)
        self.assertEqual(self.backend(retries=1).complete("x"), "OK")
        self.assertEqual(len(self.calls()), 2)
        self.record.write_text("", encoding="utf-8")
        self.plan({"stdout": json.dumps(busy), "exit": 1})
        with self.assertRaises(BackendError) as caught:
            self.backend(retries=1).complete("x")
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(len(self.calls()), 2)

    def test_a_retry_hint_never_turns_billing_or_a_usage_limit_into_a_retry(self):
        """Second re-review of 0.12.0: both were `unknown` and called the CLI twice."""
        self.plan({"stdout": lines(turn_failed("Workspace out of credits. Retry after 2 seconds.")), "exit": 1},
                  CODEX_OK, version="codex-cli 0.172.0")
        with self.assertRaises(BackendError) as caught:
            self.backend("codex", retries=1).complete("x")
        self.assertEqual(caught.exception.kind, "billing")
        self.assertEqual(len(self.calls()), 1)
        self.record.write_text("", encoding="utf-8")
        self.plan({"stdout": lines(turn_failed("You've hit your usage limit. Try again in 30 seconds.")), "exit": 1},
                  CODEX_OK, version="codex-cli 0.172.0")
        with self.assertRaises(UsageLimitReached):  # `improve` pauses
            self.backend("codex", retries=1).complete("x")
        self.assertEqual(len(self.calls()), 1)
        self.record.write_text("", encoding="utf-8")
        self.plan({"stdout": lines(turn_failed("HTTP 429: quota exceeded for tokens per minute. Retry after 2 "
                                               "seconds")), "exit": 1}, CODEX_OK, version="codex-cli 0.172.0")
        self.assertEqual(self.backend("codex", retries=1).complete("x"), "OK")  # a generic quota: retried
        self.assertEqual(len(self.calls()), 2)

    def test_a_short_window_429_is_retried_however_it_names_its_quota_or_limit(self):
        """Third re-review of 0.12.0: generic quota or limit wording made these billing or a usage limit."""
        for message in ("HTTP 429: Your rate limit will reset in 12 seconds.",
                        "HTTP 429: You've hit your requests per minute limit. Retry after 2 seconds.",
                        "HTTP 429: You exceeded your current quota for tokens per minute. Retry after 2 seconds."):
            self.record.write_text("", encoding="utf-8")
            self.plan({"stdout": lines(turn_failed(message)), "exit": 1}, CODEX_OK, version="codex-cli 0.172.0")
            self.assertEqual(self.backend("codex", retries=1).complete("x"), "OK", message)
            self.assertEqual(len(self.calls()), 2, message)
        self.record.write_text("", encoding="utf-8")  # without a short window, the generic quota is billing
        self.plan({"stdout": lines(turn_failed("You exceeded your current quota.")), "exit": 1}, CODEX_OK,
                  version="codex-cli 0.172.0")
        with self.assertRaises(BackendError) as caught:
            self.backend("codex", retries=1).complete("x")
        self.assertEqual(caught.exception.kind, "billing")
        self.assertEqual(len(self.calls()), 1)
        self.record.write_text("", encoding="utf-8")  # a named plan limit, whatever the hint
        self.plan({"stdout": lines(turn_failed("You've hit your 5-hour limit. Retry after 2 seconds.")), "exit": 1},
                  CODEX_OK, version="codex-cli 0.172.0")
        with self.assertRaises(UsageLimitReached):
            self.backend("codex", retries=1).complete("x")
        self.assertEqual(len(self.calls()), 1)

    def test_a_failed_result_with_a_malformed_flag_is_never_the_answer(self):
        """Second re-review of 0.12.0: complete() returned "Not logged in" as the model's answer."""
        failed = {"type": "result", "subtype": "error_during_execution", "is_error": "true",
                  "errors": ["Not logged in"], "result": "Not logged in"}
        self.plan({"stdout": json.dumps(failed), "stderr": "Not logged in · Please run /login\n", "exit": 1})
        with self.assertRaises(BackendError) as caught:
            self.backend(retries=2).complete("x")
        self.assertEqual(caught.exception.kind, "auth")
        self.assertEqual(len(self.calls()), 1)
        self.record.write_text("", encoding="utf-8")
        self.plan({"stdout": json.dumps({"type": "result", "is_error": "false", "result": "OK"})})
        self.assertEqual(self.backend(retries=0).complete("x"), "OK")  # a success with a malformed flag stays one

    def test_reaching_the_cost_cap_inside_one_call_is_a_spent_budget(self):
        capped = {"type": "result", "subtype": "error_max_budget_usd", "is_error": True, "total_cost_usd": 0.75}
        self.plan({"stdout": json.dumps(capped), "exit": 1})
        budget = Budget(self.root / "spend.json", 1.0)
        backend = self.backend(budget=budget, retries=2)
        backend.detect()
        with self.assertRaises(BudgetExceeded):
            backend.run_agent("task", None, self.workdir)
        self.assertEqual(budget.today()["usd"], 0.75)  # what the cut-off call cost is counted
        self.assertEqual(len(self.calls()), 1)

    def test_codex_usage_is_parsed_and_a_finished_call_counts_as_unpriced(self):
        self.plan(CODEX_OK, version="codex-cli 0.169.0")
        budget = Budget(self.root / "spend.json", 1.0)
        backend = self.backend("codex", budget=budget)
        self.assertEqual(backend.detect().version, (0, 169, 0))
        self.assertEqual(backend.complete("x", system="SYS"), "OK")
        self.assertEqual(self.calls()[0][:8], list(backends.DEFAULTS["codex"]["complete_args"]))
        self.assertEqual(budget.today()["unpriced_calls"], 1)


if __name__ == "__main__":
    unittest.main()
