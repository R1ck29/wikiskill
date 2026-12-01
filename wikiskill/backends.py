"""LLM backends: the Claude Code CLI (`claude`) and the Codex CLI (`codex`).

WikiSkill never talks to the network itself. Every model call goes through one of
these CLIs, so whatever authentication the CLI already uses (Anthropic, Bedrock,
an internal gateway, ...) is reused as-is.

Two calls are needed:
  complete(prompt, system)        one text answer, no tools (Wiki Maintainer, Skill
                                  Proposer turns, LLM judge)
  run_agent(prompt, system, cwd)  an agentic run with tools inside `cwd`
                                  (Inference Agent); returns the final text and a
                                  readable trace of the whole trajectory

Prompts are sent on stdin and long system prompts through files, so only short
flags appear on the command line (Windows limits command lines to 32k chars and
.cmd shims mangle special characters).

A `Budget` caps what one day of budgeted (automatic) runs may spend, measured from the
cost each CLI call reports.

What the command lines look like and what their output means lives in `agent_cli`; this module
runs the processes and owns the policy: config files, retries, budgets, which failures stop a run.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import agent_cli
from .agent_cli import CallSpec, CliInfo
from .config import ConfigError
from .util import locked, read_json, write_json

log = logging.getLogger(__name__)

# The arguments of a CLI whose version is not known: the ones verified with claude 2.1.295 and
# codex-cli 0.146.1. Once the version is known (CLIBackend.detect) agent_cli adapts them to it.
# A backend config file replaces them and switches the adapting off (see docs/CONFIGURATION.md).
DEFAULTS: dict[str, dict[str, object]] = {
    kind: {"command": kind, "model_flag": model_flag,
           **{f"{mode}_args": list(agent_cli.base_args(kind, mode)) for mode in agent_cli.MODES}}
    for kind, model_flag in (("claude", "--model"), ("codex", "-m"))
}
VERSION_TIMEOUT = 15  # seconds `<command> --version` may take


_MODEL_RE = re.compile(r"\w[\w.:/@+-]*")  # Anthropic, OpenAI and Bedrock ids / ARNs (never a flag)
_LIVE: set = set()  # running CLI processes, so Ctrl+C in the main thread can stop worker-thread runs
_LIVE_LOCK = threading.Lock()
_STOP = threading.Event()  # set on Ctrl+C: no new CLI starts and no retries until reset_stop()
# what to do about a failure that stops the run ({cli} is the command)
_ADVICE = {
    "auth": "make `{cli}` work on its own (log in or set the API key), then run the same command again",
    "billing": "the account behind `{cli}` cannot be charged; fix that, then run the same command again",
    "bad_option": "this `{cli}` version does not take these arguments; set the ones it takes in a backend "
                  "config (docs/CONFIGURATION.md, section 3)",
    "old_version": "update `{cli}`, or write the arguments it takes in a backend config (docs/CONFIGURATION.md, "
                   "section 3)",
    "bad_model": "choose a model this `{cli}` can use with --model",
}


HIDDEN = "[hidden]"  # what error messages show instead of a value that may be a secret
_SECRET_MIN = 8  # shorter pinned values are words like "acceptEdits" (or too short to be a key)
# secrets any CLI or wrapper may echo, also ones that never were arguments (an env var, a header)
_SECRET_FIELD = re.compile(r"((?:token|secret|password|passwd|api[_-]?key|authorization|credentials?)"
                           r"[\\\"']*\s*[:=]\s*[\\\"']*)((?:bearer|basic|token|digest)\s+)?([^\s\\\"',}]+)",
                           re.IGNORECASE)
_SECRET_SHAPE = re.compile(r"\b(?:sk|pk|rk)-[\w-]{8,}|\b(?:bearer|basic)\s+[\w.~+/-]{8,}=*", re.IGNORECASE)
# what a CLI says after `token:` about the value instead of the value itself (kept, it is the diagnosis)
_REASONS = frozenset({"expired", "invalid", "missing", "required", "revoked", "malformed", "rejected", "denied",
                      "unauthorized", "incorrect", "unknown", "empty", "none", "null", "undefined", "unset",
                      "absent", "not", "failed", "refused", "wrong", "bad", "disabled", "unsupported",
                      "bearer", "basic", "digest"})  # a scheme with nothing after it
# a pinned TOML override (codex -c key="value"): a dotted key of bare, "basic" and 'literal' parts, then =
_TOML_PART = r"(?:[\w-]+|\"(?:[^\"\\\n]|\\.)*\"|'[^'\n]*')"
_TOML_KEY = re.compile(rf"\s*{_TOML_PART}(?:\s*\.\s*{_TOML_PART})*\s*=")
# the four TOML strings (multi-line basic, multi-line literal, basic, literal) as TOML 1.0 reads them:
# a multi-line string may end in one or two of its own quotes; a comment outside a string is skipped
# whole, so its quotes delimit nothing
_TOML_STRING = re.compile(r'"""((?:[^"\\]|\\.|"(?!""))*)("{3,5})'
                          r"|'''((?:[^']|'(?!''))*)('{3,5})"
                          r'|"((?:[^"\\\n]|\\.)*)"'
                          r"|'([^'\n]*)'"
                          r"|#[^\n]*", re.DOTALL)
_TOML_ESCAPE = re.compile(r'\\(?:([btnfre"\\])|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8})|x([0-9A-Fa-f]{2})'
                          r'|[ \t]*\r?\n\s*)')  # the last: a line-ending backslash (multi-line only)
_TOML_ESCAPED = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", "e": "\x1b", '"': '"', "\\": "\\"}
_SCHEME = re.compile(r"(?:bearer|basic|token|digest)\s+(\S+)", re.IGNORECASE)  # "Bearer <credential>"
_ENDPOINT = re.compile(r"https?://[\w.\-]+(?::\d+)?/?")  # a bare host (and port): where, not who


def secret_values(args: list[str]) -> tuple[str, ...]:
    """What of `args` (arguments a config pins) an error message may not show, longest first.

    Every value of 8 characters or more (not the option names, not the words of the automatic arguments,
    not a bare endpoint), the strings inside a JSON value (claude's --settings holds env vars), the value of
    a TOML override (codex -c key="value") and the strings quoted in it, and their escaped forms."""
    safe = {arg for kind in agent_cli.KINDS for mode in agent_cli.MODES
            for info in (agent_cli.unknown(kind), agent_cli.CliInfo(kind, (999,)))
            for arg in agent_cli.base_args(kind, mode, info)}
    values: set[str] = set()
    for arg in args:
        value = arg.split("=", 1)[1] if arg.startswith("-") and "=" in arg else "" if arg.startswith("-") else arg
        if len(value) < _SECRET_MIN or value in safe:
            continue
        values.update(v for text in _parts(value) if len(text) >= _SECRET_MIN and not _ENDPOINT.fullmatch(text)
                      for v in (text, json.dumps(text)[1:-1], repr(text)[1:-1]))
    return tuple(sorted(values, key=len, reverse=True))


def _parts(value: str) -> list[str]:
    """`value` and what a CLI may echo of it once parsed: JSON string leaves, a TOML value and its strings,
    and the credential after an authorization scheme ("Bearer <credential>")."""
    found = [value]
    with contextlib.suppress(ValueError):
        found += _json_strings(json.loads(value))
    key = _TOML_KEY.match(value)
    if key:
        said = value[key.end():].strip()
        found += [said, said.strip("\"'"), *_toml_strings(said)]  # codex keeps an unparsable value unquoted
    return found + [m.group(1) for text in found for m in [_SCHEME.match(text)] if m]


def _toml_strings(text: str) -> list[str]:
    """The strings in the TOML value `text` as a TOML parser reads them, and as they were written."""
    found = []
    for match in _TOML_STRING.finditer(text):
        multi_basic, basic_end, multi_literal, literal_end, basic, literal = match.groups()
        if multi_basic is not None:
            written = multi_basic + basic_end[3:]
            found += [written, _toml_unescape(_multi_line(written))]
        elif multi_literal is not None:
            written = multi_literal + literal_end[3:]
            found += [written, _multi_line(written)]
        elif basic is not None:
            found += [basic, _toml_unescape(basic)]
        elif literal is not None:
            found.append(literal)
    return found


def _multi_line(text: str) -> str:
    """A multi-line TOML string as read: CRLF is a newline, and a newline right after the quotes goes."""
    return text.replace("\r\n", "\n").removeprefix("\n")


def _toml_unescape(text: str) -> str:
    def one(match: re.Match) -> str:
        name, *codes = match.groups()
        if name:
            return _TOML_ESCAPED[name]
        code = next((c for c in codes if c), None)
        if code is None:
            return ""  # a line-ending backslash joins the lines
        try:
            return chr(int(code, 16))
        except ValueError:  # beyond U+10FFFF: not TOML, so keep it as written
            return match.group(0)
    return _TOML_ESCAPE.sub(one, text)


def _json_strings(data: Any) -> list[str]:
    if isinstance(data, str):
        return [data]
    items = data.values() if isinstance(data, dict) else data if isinstance(data, list) else ()
    return [text for item in items for text in _json_strings(item)]


def redact(text: str, values: tuple[str, ...] = ()) -> str:
    """`text` (what a CLI said) with `values` and anything shaped like a secret replaced by HIDDEN.

    agent_cli cuts long messages, so a value may also be cut at either end of `text`, or `text` may be
    nothing but a cut piece of it: that part goes too. A reason word after a label such as `token:`
    ("expired", "invalid") stays; any other value after it goes."""
    for value in values:
        text = text.replace(value, HIDDEN)
        for size in range(min(len(value) - 1, len(text)), 3, -1):
            if text.endswith(value[:size]):
                text = text[:-size] + HIDDEN
                break
        for size in range(min(len(value) - 1, len(text)), 3, -1):
            if text.startswith(value[-size:]):
                text = HIDDEN + text[size:]
                break
    text = _SECRET_FIELD.sub(_hide_field, text)
    return _SECRET_SHAPE.sub(HIDDEN, text)


def _hide_field(match: re.Match) -> str:
    label, scheme, said = match.groups()
    if said == HIDDEN or (not scheme and said.lower().rstrip(".;:!") in _REASONS):
        return match.group(0)  # already hidden, or a reason such as "token: expired"
    return label + HIDDEN  # the scheme goes too: "Basic" says how to read what follows


class BackendError(RuntimeError):
    """The CLI could not be run or returned no usable answer.

    `kind` is one of agent_cli.errors: it says whether trying again can help (`retryable`) and whether
    the whole run must stop because every further call would fail the same way (`fatal`).
    """

    def __init__(self, message: str, kind: str = "unknown") -> None:
        super().__init__(message)
        self.kind = kind

    @property
    def retryable(self) -> bool:
        return self.kind in agent_cli.RETRYABLE

    @property
    def fatal(self) -> bool:
        return self.kind in agent_cli.FATAL


class StoppedError(BackendError):
    """The run was stopped by the user (Ctrl+C); never retried."""

    def __init__(self, message: str) -> None:
        super().__init__(message, kind="stopped")


class BudgetExceeded(RuntimeError):
    """Today's budget is spent: the run stops (not retried, nothing scored) and resumes from its saved stage."""


class UsageLimitReached(BudgetExceeded):
    """The CLI's own usage limit is reached: the run stops like a spent budget and resumes after the reset."""


class Budget:
    """A daily limit in USD for budgeted runs, kept in a ledger file (<workspace>/spend.json).

    Spend is the cost each CLI call reports. A CLI that reports none (codex) cannot be
    measured, so it gets one budgeted run a day instead; a run the CLI's usage limit stopped
    (`pause`) may still be resumed the same day, once. A `shared` budget (the total of all
    automatic runs) is charged and checked together with this one. Ledger updates hold an OS
    lock, so runs of other workspaces that share a ledger never overwrite each other's spend.
    """

    def __init__(self, path: Path, limit: float, shared: Budget | None = None, label: str = "today's budget") -> None:
        self.path, self.limit, self.shared, self.label = Path(path), limit, shared, label
        self._lock = threading.Lock()  # rollout workers share one budget

    def today(self) -> dict[str, Any]:
        """Today's ledger: spend in USD, calls that reported no cost, runs started, and the ledger of the
        run a usage limit stopped ("paused": that run may resume although its day's one run is used)."""
        try:
            data = read_json(self.path)
        except (OSError, ValueError):
            data = None
        day = {"date": time.strftime("%Y-%m-%d"), "usd": 0.0, "unpriced_calls": 0, "runs": 0, "paused": ""}
        if isinstance(data, dict) and data.get("date") == day["date"]:
            for key, default in day.items():
                if isinstance(data.get(key), type(default)):
                    day[key] = data[key]
        return day

    def blocked(self, owner: str | None = None) -> str | None:
        """Why no new budgeted run may start today, or None."""
        owner = owner or str(self.path.resolve())
        day = self.today()
        if day["usd"] >= self.limit:
            return self._spent(day)
        if day["unpriced_calls"] and day["runs"] and day["paused"] != owner:
            return "the CLI reports no cost, so budgeted runs are limited to one a day"
        return self.shared.blocked(owner) if self.shared else None

    def start_run(self) -> None:
        reason = self.blocked()
        if reason:
            raise BudgetExceeded(reason)
        for budget in self._chain():
            with budget._update() as day:
                day["runs"] += 1
                day["paused"] = ""  # a resumed run uses its pause up

    def pause(self) -> None:
        """The run stopped at the CLI's usage limit before it finished: let it resume today (once per pause).

        The shared ledger keeps only the last paused workspace: another one waits for a new day (never overspends)."""
        for budget in self._chain():
            with budget._update() as day:
                day["paused"] = str(self.path.resolve())

    def check(self) -> None:
        """Raise BudgetExceeded before a call once today's spend reached a limit."""
        for budget in self._chain():
            day = budget.today()
            if day["usd"] >= budget.limit:
                raise BudgetExceeded(budget._spent(day))

    def remaining(self) -> float:
        """USD left today before the nearest limit (this budget's or the shared one's); never below 0."""
        return max(0.0, min(budget.limit - budget.today()["usd"] for budget in self._chain()))

    def _spent(self, day: dict[str, Any]) -> str:
        return f"{self.label} of ${self.limit:.2f} is spent (${day['usd']:.2f})"

    def add(self, usd: float | None) -> None:
        for budget in self._chain():
            with budget._update() as day:
                if usd is None:
                    day["unpriced_calls"] += 1
                else:
                    day["usd"] = round(day["usd"] + usd, 6)

    def _chain(self) -> list[Budget]:
        return [self] + ([self.shared] if self.shared else [])

    @contextlib.contextmanager
    def _update(self) -> Iterator[dict[str, Any]]:
        """Today's ledger to change in place; written back under the thread and OS locks."""
        with self._lock, contextlib.ExitStack() as stack:
            with contextlib.suppress(OSError):  # a drive without file locks: count without the OS lock
                self.path.parent.mkdir(parents=True, exist_ok=True)
                stack.enter_context(locked(self.path.with_name(self.path.name + ".lock")))
            day = self.today()
            yield day
            write_json(self.path, day)


@dataclass(frozen=True)
class AgentResult:
    final_text: str
    trace: str
    ok: bool
    error: str = ""
    infra_error: bool = False  # the CLI itself failed (timeout, API error): retry later, don't score


@dataclass(frozen=True)
class BackendConfig:
    """How to run one CLI. `complete_args` / `agent_args` left out (None) are chosen for the CLI version;
    given ones (a config file's, or a Python caller's as in 0.11.0) are `pinned`: used as written, never
    adapted, never shown by `check` (they may hold secrets, e.g. an API key in claude's --settings)."""

    kind: str
    command: str
    model: str | None = None
    model_flag: str = "--model"
    complete_args: tuple[str, ...] | None = None
    agent_args: tuple[str, ...] | None = None
    timeout: int = 1800
    retries: int = 2
    retry_wait: float = 10.0
    # the modes ("complete", "agent") whose arguments were given; None: worked out from the arguments
    pinned: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.retries, int) or isinstance(self.retries, bool) or self.retries < 0:
            raise ConfigError(f"retries must be a whole number of 0 or more, not {self.retries!r}")
        pinned = set(self.pinned or ())
        for mode in agent_cli.MODES:
            args = getattr(self, f"{mode}_args")
            # left out: the arguments of an unknown version until the backend reads the real one
            default = tuple(agent_cli.base_args(self.kind, mode)) if self.kind in agent_cli.KINDS else ()
            chosen = default if args is None else tuple(str(a) for a in args)
            # given (pinned=None), or other than the defaults (also through dataclasses.replace): used as written
            if (self.pinned is None and args is not None) or chosen != default:
                pinned.add(mode)
            object.__setattr__(self, f"{mode}_args", chosen)
        object.__setattr__(self, "pinned", frozenset(pinned))


def load_backend_config(kind: str, model: str | None = None,
                        config_path: Path | None = None) -> BackendConfig:
    """Built-in defaults for `kind`, overridden by the `kind` section of a JSON config file."""
    if kind not in DEFAULTS:
        raise ConfigError(f"unknown backend {kind!r}; choose from {sorted(DEFAULTS)}")
    # the arguments are left out unless the file writes them: then they are chosen for the CLI version
    values = {key: value for key, value in DEFAULTS[kind].items() if not key.endswith("_args")}
    if config_path:
        overrides = read_json(Path(config_path)).get(kind, {})
        unknown = set(overrides) - (set(BackendConfig.__dataclass_fields__) - {"pinned"})
        if unknown:
            raise ConfigError(f"unknown keys in backend config: {sorted(unknown)}")
        for key in (f"{mode}_args" for mode in agent_cli.MODES):
            # written means pinned: null would silently pick the automatic arguments (bypassPermissions)
            if key in overrides and not isinstance(overrides[key], list):  # the value is not shown: a secret?
                found = "null" if overrides[key] is None else f"a {type(overrides[key]).__name__}"
                raise ConfigError(f"{key} in a backend config must be a list of arguments, not {found}; "
                                  "leave the key out for the arguments chosen for the CLI version")
        values.update(overrides)
    values["kind"] = kind
    if model:
        values["model"] = model
    if values.get("model") and not _MODEL_RE.fullmatch(values["model"]):
        raise ConfigError(f"invalid model name {values['model']!r}")
    return BackendConfig(**values)


class CLIBackend:
    """Shared subprocess handling; subclasses build arguments and parse output."""

    reports_cost = False  # does the CLI report the cost of each call (see Budget)?

    def __init__(self, config: BackendConfig, budget: Budget | None = None) -> None:
        self.config = config
        self.budget = budget
        self.cli: CliInfo = agent_cli.unknown(config.kind)  # the version, once detect() has looked
        self._detected = False
        # a wrapper may echo its arguments when it fails: no pinned value goes on into an error or a log
        self._secrets = secret_values([arg for mode in sorted(config.pinned) for arg in getattr(config, f"{mode}_args")])

    @property
    def name(self) -> str:
        return f"{self.config.kind}:{self.config.model or 'default-model'}"

    def complete(self, prompt: str, system: str | None = None) -> str:
        with tempfile.TemporaryDirectory(prefix="wikiskill-") as tmp:
            return self._retry(lambda: self._call("complete", prompt, system, Path(tmp), Path(tmp)), "complete").text

    def run_agent(self, prompt: str, system: str | None, cwd: Path) -> AgentResult:
        with tempfile.TemporaryDirectory(prefix="wikiskill-") as tmp:
            try:
                outcome = self._retry(lambda: self._call("agent", prompt, system, Path(cwd), Path(tmp)), "agent")
            except BackendError as e:
                if e.fatal:  # every other task would fail the same way: stop the run, do not score an outage
                    raise
                return AgentResult("", f"(agent run failed: {e})", ok=False, error=str(e), infra_error=True)
            return AgentResult(outcome.text, outcome.trace, ok=True)

    # ----- version and arguments ---------------------------------------------------
    def detect(self) -> CliInfo:
        """Ask the CLI for its version (`--version`, once) so the arguments fit it; unknown when that fails."""
        exe = shutil.which(self.config.command)
        if self._detected or not exe:
            return self.cli
        try:
            returncode, stdout, stderr = run_process([exe, *agent_cli.VERSION_ARGS], "",
                                                     Path(tempfile.gettempdir()), VERSION_TIMEOUT)
        except StoppedError:
            raise
        except (BackendError, OSError):
            returncode, stdout, stderr = None, "", ""
        # only a command that succeeded tells the version; a warning may be on one stream, the version on the other
        self.cli = agent_cli.parse_version(self.config.kind, f"{stdout}\n{stderr}" if returncode == 0 else "")
        self._detected = True
        log.debug("%s is %s", self.config.command, self.cli.label())
        return self.cli

    def base_args(self, mode: str) -> tuple[str, ...]:
        """The fixed arguments of a call: the config's as written, else the ones for this CLI version.

        Raises BackendError (`old_version`) when the version is known to lack what an unattended run needs."""
        if mode in self.config.pinned:
            return getattr(self.config, f"{mode}_args")
        problem = self.unsupported()
        if problem:
            raise BackendError(problem, "old_version")
        return agent_cli.base_args(self.config.kind, mode, self.cli)

    def unsupported(self) -> str | None:
        """Why a call whose arguments are chosen automatically cannot run with this CLI version, or None."""
        reason = agent_cli.unsupported(self.cli)
        if not reason or set(agent_cli.MODES) <= self.config.pinned:
            return None
        return _with_advice(reason, "old_version", self.config.command)

    def describe(self) -> list[str]:
        """Lines for `check`: the version found and how the arguments of each call are chosen.

        Arguments the config gives are not shown: they may hold secrets (claude's --settings takes JSON
        with environment variables), and `check` output is often pasted into issues and agent logs."""
        lines = [f"version: {self.cli.label()}"]
        if self.cli.version is None and self.config.pinned != set(agent_cli.MODES):
            lines.append(f"  the version could not be read: using the arguments verified with "
                         f"{self.config.kind} {agent_cli.VERIFIED[self.config.kind]}")
        problem = self.unsupported()
        for mode in agent_cli.MODES:
            if mode in self.config.pinned:
                lines.append(f"{mode} arguments: set by the backend config, used as written (not shown)")
            elif problem:
                lines.append(f"{mode} arguments: none for this version: {problem}")
            else:
                source = "chosen for this version" if self.cli.version else "defaults"
                shown = " ".join(arg or '""' for arg in self.base_args(mode))
                lines.append(f"{mode} arguments ({source}): {shown}")
        return lines

    def _args(self, mode: str, prompt: str, system: str | None, cwd: Path, tmp: Path) -> tuple[list[str], str]:
        """The command line and the stdin text of one call."""
        kind = self.config.kind
        base = self.base_args(mode)
        # one call may not spend more than what is left of today's budget (given arguments stay as written).
        # The CLI caps at its own estimate, so a call may still overshoot a little; parallel calls each get
        # the whole remainder (docs/design/REDESIGN.md, section 9).
        cap = self.budget.remaining() if self.budget and mode not in self.config.pinned else None
        if cap is not None and self.cli.has("max_budget_usd") and agent_cli.cost_cap(cap) is None:
            raise BudgetExceeded(f"less than ${agent_cli.MIN_COST_CAP_USD:.2f} is left of {self.budget.label}")
        system_file = _write_prompt_file(tmp, "system.md", system) if system and kind == "claude" else None
        spec = CallSpec(mode, self.config.model, system_file, str(cwd), cap)
        args = agent_cli.call_args(kind, base, spec, self.cli, self.config.model_flag)
        return args, agent_cli.join_prompt(kind, system, prompt)

    def _call(self, mode: str, prompt: str, system: str | None, cwd: Path, tmp: Path) -> agent_cli.Outcome:
        if self.budget:
            self.budget.check()
        args, stdin = self._args(mode, prompt, system, cwd, tmp)
        returncode, stdout, stderr = self._run(args, stdin, cwd)
        outcome = agent_cli.parse_output(self.config.kind, mode, stdout)
        error = self._exit_error(returncode, stderr, outcome.error)
        if stdout.strip():  # a CLI that printed nothing never got to the model (as before 0.12.0)
            self._charge(outcome, error)
        if error:
            self._fail(error, None if error is outcome.error else returncode)
        return outcome

    @staticmethod
    def _exit_error(returncode: int, stderr: str, parsed: agent_cli.CallError | None) -> agent_cli.CallError | None:
        """The failure of a call: what the output says when it names one, else what stderr says.

        A wrapper may print a banner on stdout and the real failure (an unknown option) on stderr, so a
        non-zero exit never discards stderr just because stdout is not empty."""
        if returncode == 0 or parsed is None or parsed.kind not in ("incomplete", "unknown"):
            return parsed  # a finished answer, or a failure the output names
        from_stderr = agent_cli.classify_exit(returncode, stderr) if stderr.strip() else None
        if from_stderr and (from_stderr.kind != "unknown" or parsed.kind == "incomplete"):
            return from_stderr
        return parsed

    def _charge(self, outcome: agent_cli.Outcome, error: agent_cli.CallError | None = None) -> None:
        """Add the call to today's ledger. Calls that fail with output cost too; a cut-off call adds nothing,
        and neither does a call the CLI refused before the model did any work (a usage limit, a bad login)."""
        if not self.budget:
            return
        cost = outcome.usage.cost_usd if outcome.usage else None
        if cost is not None:
            self.budget.add(cost)
        elif not self.reports_cost and not (error and error.fatal):
            self.budget.add(None)

    def _fail(self, error: agent_cli.CallError, returncode: int | None = None) -> None:
        """Raise the exception for a failure the CLI reported (what it said, with echoed secrets hidden)."""
        cli = self.config.command
        said = redact(error.message, self._secrets)
        message = (f"{cli} exited {returncode}: {said}" if returncode is not None
                   else f"{self.config.kind} error: {said}")
        if error.kind == "usage_limit":
            raise UsageLimitReached(f"the usage limit of `{cli}` is reached ({said})")
        if error.kind == "cost_cap":
            raise BudgetExceeded(f"one call used up what was left of {self.budget.label if self.budget else 'the budget'}")
        raise BackendError(_with_advice(message, error.kind, cli), error.kind)

    # ----- subprocess ----------------------------------------------------------
    def _run(self, args: list[str], stdin: str, cwd: Path) -> tuple[int, str, str]:
        """Run the CLI: (exit code, stdout, stderr). Raises only when it could not run or ran too long."""
        exe = shutil.which(self.config.command)
        if not exe:
            raise BackendError(f"command {self.config.command!r} not found on PATH", "not_found")
        returncode, stdout, stderr = run_process([exe, *args], stdin, cwd, self.config.timeout)
        if returncode is None:
            raise BackendError(f"{self.config.command} timed out after {self.config.timeout}s", "timeout")
        return returncode, stdout, stderr

    def _retry(self, call: Callable, mode: str | None = None):
        """`call` with up to `retries` retries; once more from the start if a rejected argument made the
        backend read the CLI's version and that changed the arguments (at most 2 x (retries + 1) calls)."""
        try:
            return self._attempts(call)
        except BackendError as e:
            if e.kind != "bad_option" or not self._adapt(mode):
                raise
            log.warning("%s rejected an argument (%s); trying again with the arguments for %s",
                        self.config.command, e, self.cli.label())
            return self._attempts(call)

    def _attempts(self, call: Callable):
        attempts = self.config.retries + 1
        for attempt in range(1, attempts + 1):
            try:
                return call()
            except StoppedError:
                raise  # Ctrl+C or a failure elsewhere in the run: no new CLI starts
            except BackendError as e:
                if not e.retryable:  # waiting does not help: a login, a model name, a missing command
                    raise BackendError(_with_advice(str(e), e.kind, self.config.command), e.kind) from e
                if attempt == attempts or _STOP.is_set():
                    raise
                log.warning("%s call failed (attempt %d/%d): %s", self.name, attempt, attempts, e)
                if _STOP.wait(self.config.retry_wait * attempt):  # wakes early on Ctrl+C
                    raise StoppedError("stopped by the user") from e

    def _adapt(self, mode: str | None) -> bool:
        """After the CLI rejected an argument: look up its version if nobody did; True when that changes
        the arguments of this call (a library user who never called detect() gets the right ones this way)."""
        if self._detected or mode is None:
            return False
        before = self.base_args(mode)
        self.detect()
        return before != self.base_args(mode)

    # ----- kept for callers of 0.11.0 --------------------------------------------------
    def _parse_complete(self, stdout: str) -> str:
        return self._parsed("complete", stdout).text

    def _parse_agent(self, stdout: str) -> AgentResult:
        outcome = self._parsed("agent", stdout)
        return AgentResult(outcome.text, outcome.trace, ok=True)

    def _parsed(self, mode: str, stdout: str) -> agent_cli.Outcome:
        outcome = agent_cli.parse_output(self.config.kind, mode, stdout)
        if outcome.error:
            self._fail(outcome.error)
        return outcome

    def _cost(self, stdout: str) -> float | None:
        """USD the call reports, or None when the CLI reports no cost."""
        usage = agent_cli.parse_output(self.config.kind, "agent", stdout).usage
        return usage.cost_usd if usage else None


def _with_advice(message: str, kind: str, command: str) -> str:
    advice = _ADVICE.get(kind, "").format(cli=command)
    return f"{message}; {advice}" if advice and advice not in message else message


def run_process(argv: list[str], stdin: str, cwd: Path, timeout: float) -> tuple[int | None, str, str]:
    """Run a command; on timeout kill its whole process tree. Returns (returncode or None, stdout, stderr).

    npm-installed CLIs are .cmd shims (Windows) or wrapper scripts, so killing only the
    direct child would leave the real agent running and holding the output pipes.
    """
    extra = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW} if os.name == "nt"
             else {"start_new_session": True})
    with _LIVE_LOCK:  # checked under the lock so kill_all_running cannot miss a process
        if _STOP.is_set():
            raise StoppedError("stopped by the user")
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", cwd=str(cwd), **extra)
        _LIVE.add(proc)
    try:
        stdout, stderr = proc.communicate(stdin, timeout=timeout)
        return proc.returncode, stdout, stderr
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=10)
        return None, "", ""
    except BaseException:  # Ctrl+C or any error: the CLI runs in its own group, so stop it explicitly
        _kill_tree(proc)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream:
                stream.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=10)
        raise
    finally:
        with _LIVE_LOCK:
            _LIVE.discard(proc)


def kill_all_running() -> None:
    """Stop every CLI started by run_process and refuse new ones (used when the user presses Ctrl+C)."""
    with _LIVE_LOCK:
        _STOP.set()
        procs = list(_LIVE)
    for proc in procs:
        _kill_tree(proc)


def refuse_new_runs() -> None:
    """Let no new CLI start and no retry wait go on until reset_stop(); running ones are left alone."""
    with _LIVE_LOCK:
        _STOP.set()


def reset_stop() -> None:
    """Allow CLI runs again (called at the start of each batch of rollouts)."""
    _STOP.clear()


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        proc.kill()


def _write_prompt_file(tmp: Path, name: str, text: str) -> str:
    path = tmp / name
    path.write_text(text, encoding="utf-8")
    return str(path)


class ClaudeBackend(CLIBackend):
    """`claude -p`: system prompts via --system-prompt-file / --append-system-prompt-file."""

    reports_cost = True


class CodexBackend(CLIBackend):
    """`codex exec`: Codex has no system-prompt flag, so the system text leads the stdin prompt."""


BACKENDS = {"claude": ClaudeBackend, "codex": CodexBackend}


def make_backend(kind: str, model: str | None = None, config_path: Path | None = None,
                 budget: Budget | None = None) -> CLIBackend:
    return BACKENDS[kind](load_backend_config(kind, model, config_path), budget)

