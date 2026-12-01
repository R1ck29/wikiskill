"""Command line interface: `python -m wikiskill <command> ...` (see README.md)."""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import math
import platform
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import __version__
from .backends import Budget, BudgetExceeded, UsageLimitReached, make_backend
from .config import ConfigError, Suite, load_suite
from .evaluate import compare_reports, evaluate
from .evolve import Evolution, EvolveOptions, has_work
from .improve import (
    AUTO,
    BACKGROUND_ERR,
    FEEDBACK,
    FIRST_ROUND,
    ITERATIONS,
    MIN_NEW,
    automatic_budget,
    background_error,
    background_log,
    export_skills,
    feedback_footer,
    forget,
    load_settings,
    merge_ready,
    pending,
    record_failure,
    record_feedback,
    rows_needed,
    rows_to_start,
    save_settings,
    set_total_limit,
    start_improve,
    startable,
    total_budget,
    unfinished_round,
    work_root,
)
from .review import apply_sheet, collect
from .scoring import HumanReviewPending, extract_answer
from .skills import copy_skills, load_skills
from .workspace import LockBusy, Workspace, resolve_workspace

log = logging.getLogger("wikiskill")
# bundled examples sit next to the package (repository root, or the skill folder made by tools/integrate.py)
EXAMPLES = {p.name: p for p in (Path(__file__).resolve().parent.parent / "examples").glob("*")
            if (p / "suite.json").is_file()}
EXIT_ERROR, EXIT_CONFIG, EXIT_REVIEW = 1, 2, 3


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles may not be UTF-8
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    argv = sys.argv[1:] if argv is None else argv
    log_path = _log_option(argv)
    if log_path:  # before parsing, so even a usage error reaches the log of an automatic run
        sys.stdout = sys.stderr = open(log_path, "a", encoding="utf-8", errors="replace", buffering=1)  # noqa: SIM115
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    try:
        return args.func(args) or 0
    except HumanReviewPending as e:
        print(f"\nHuman review needed: open {e.sheet}, fill in the 'verdict' column "
              f"(OK / NG / 0-1) for {len(e.missing)} row(s), save it, and run the same command again.")
        return EXIT_REVIEW
    except (ConfigError, ValueError, FileNotFoundError) as e:  # fix the input, then run again
        print(f"error: {e}", file=sys.stderr)
        return EXIT_CONFIG
    except (RuntimeError, OSError) as e:  # CLI/model failures, locks, disk errors: run again to resume
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR


def _log_option(argv: list[str]) -> Path | None:
    """`improve --log FILE` (or --log=FILE). Opened by this process: only its own handle appends on Windows."""
    if not argv or argv[0] != "improve":
        return None
    for i, arg in enumerate(argv):
        if arg.startswith("--log="):
            return _path(arg[len("--log="):])
        if arg == "--log" and i + 1 < len(argv):
            return _path(argv[i + 1])
    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wikiskill", description="WikiSkill: evolve agent skills with a persistent wiki.")
    parser.add_argument("--version", action="version", version=f"wikiskill {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    _add_run_commands(sub)
    _add_helper_commands(sub)
    return parser


def _add_run_commands(sub: Any) -> None:
    """Commands that run agents: check, evolve, improve, evaluate, review."""
    p = sub.add_parser("check", help="check Python, the CLI backend and (optionally) a suite")
    _backend_args(p)
    p.add_argument("--suite", type=_path, help="also validate this suite")
    p.add_argument("--no-call", action="store_true", help="do not make test calls to the model")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("evolve", help="run the WikiSkill loop (resumes if the workspace exists)")
    p.add_argument("suite", type=_path)
    p.add_argument("--workspace", type=_path, required=True)
    _backend_args(p)
    _run_args(p)
    defaults = EvolveOptions()
    p.add_argument("--iterations", type=int, default=defaults.iterations, help="K (default %(default)s)")
    p.add_argument("--seed", type=int, default=defaults.seed)
    p.add_argument("--max-turns", type=int, default=defaults.max_turns, help="Skill Proposer turn limit")
    p.set_defaults(func=cmd_evolve)

    p = sub.add_parser("improve", help="keep improving: resume, or add pending feedback as tasks and evolve on")
    p.add_argument("suite", type=_path)
    p.add_argument("--workspace", type=_path, required=True, help="workspace folder (kept across rounds)")
    _backend_args(p)
    _run_args(p)
    p.add_argument("--iterations", type=int, default=ITERATIONS, help="iterations per round (default %(default)s)")
    p.add_argument("--min-new", type=int, default=MIN_NEW,
                   help="pending feedback rows needed to start a new round (default %(default)s)")
    p.add_argument("--export", type=_path, help="also copy the skills here, e.g. ~/.claude/skills")
    p.add_argument("--wait", action="store_true",
                   help="wait for a run that holds the workspace instead of failing (used by the automatic start)")
    p.add_argument("--daily-budget", type=_usd, metavar="USD",
                   help="stop for the day once budgeted runs of this workspace spent this much "
                        "(as reported by the CLI; the automatic start uses 10 unless one is saved)")
    p.add_argument("--log", type=_path, help="append all output to this file (used by the automatic start)")
    p.add_argument("--automatic", action="store_true", help=argparse.SUPPRESS)  # started by feedback
    p.set_defaults(func=cmd_improve)

    p = sub.add_parser("evaluate", help="score a split with evolved skills (or none)")
    p.add_argument("suite", type=_path)
    p.add_argument("--out", type=_path, required=True, help="output folder (report.json, runs/)")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--workspace", type=_path, help="use the skills of this workspace")
    source.add_argument("--skills", type=_path, help="use the skills in this folder")
    source.add_argument("--no-skills", action="store_true", help="baseline without skills")
    p.add_argument("--split", default="test", choices=["train", "val", "test"])
    _backend_args(p)
    _run_args(p)
    p.set_defaults(func=cmd_evaluate)

    p = sub.add_parser("review", help="hybrid mode: run tasks once and write a sheet for a person to check")
    p.add_argument("suite", type=_path)
    p.add_argument("--out", type=_path, required=True)
    p.add_argument("--splits", default="train,val,test", help="comma separated (default %(default)s)")
    _backend_args(p)
    p.add_argument("--workers", type=int, default=EvolveOptions().workers, help="parallel agent runs")
    p.set_defaults(func=cmd_review)


def _add_helper_commands(sub: Any) -> None:
    """Commands that only read or write files: compare, review-apply, feedback, status, export."""
    p = sub.add_parser("compare", help="paired bootstrap test between two report.json files (B minus A)")
    p.add_argument("report_a", type=_path)
    p.add_argument("report_b", type=_path)
    p.add_argument("--iterations", type=int, default=1000)
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("review-apply", help="hybrid mode: copy reviewed answers/rubrics into the tasks file")
    p.add_argument("suite", type=_path)
    p.add_argument("sheet", type=_path)
    p.set_defaults(func=cmd_review_apply)

    p = sub.add_parser("init", help="start a suite from a bundled example and copy input files into it")
    p.add_argument("suite", type=_path, help="new suite folder")
    p.add_argument("--like", choices=sorted(EXAMPLES), required=True, help="example to start from")
    p.add_argument("--inputs", type=_path, help="folder whose files become the suite's input files")
    p.add_argument("--workspace", type=_path,
                   help="learn from feedback alone: feedback starts `improve` with this workspace by itself "
                        f"(the first round after {FIRST_ROUND} rows)")
    p.add_argument("--export", type=_path, help="with --workspace: copy the skills here, e.g. ~/.claude/skills")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("list", help="list the suites in a folder with their feedback and automatic start")
    p.add_argument("--root", type=_path, default=None, help="folder to look in (default ~/wikiskill-work)")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("budget", help="show (or set) the daily total of all automatic runs")
    p.add_argument("--total", type=float, help="new daily total in USD for all automatic runs together")
    p.set_defaults(func=cmd_budget)

    p = sub.add_parser("feedback", help="queue a judged real-world result for the next `improve`")
    p.add_argument("suite", type=_path)
    p.add_argument("--verdict", choices=["good", "bad"], required=True)
    p.add_argument("--prompt", required=True, help="the request the user made")
    p.add_argument("--output", help="the result that was produced (required for good)")
    p.add_argument("--correct", help="the correct result, when the user gave one")
    p.add_argument("--note", help="the user's reason or comment")
    p.add_argument("--file", type=_path, action="append", default=[], help="input file of the request (repeatable)")
    p.set_defaults(func=cmd_feedback)

    p = sub.add_parser("forget", help="take back a recorded feedback row (a wrong judgement or answer)")
    p.add_argument("suite", type=_path)
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--last", action="store_true", help="the newest recorded row")
    which.add_argument("--id", help="the id printed by `feedback` (fb-...)")
    p.set_defaults(func=cmd_forget)

    p = sub.add_parser("status", help="show the progress of a workspace")
    p.add_argument("workspace", type=_path)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("export", help="copy evolved skills into a Claude Code / Codex skills folder")
    p.add_argument("workspace", type=_path)
    p.add_argument("--dest", type=_path, required=True,
                   help="e.g. .claude/skills (Claude Code) or .agents/skills (Codex)")
    p.add_argument("--force", action="store_true", help="overwrite skills that already exist in --dest")
    p.add_argument("--suite", type=_path, help="add the feedback footer for this suite (as `improve --export` does)")
    p.set_defaults(func=cmd_export)


def _path(value: str) -> Path:
    return Path(value).expanduser()  # PowerShell and quoted paths leave ~ unexpanded


def _usd(value: str) -> float:
    amount = float(value)
    if not (math.isfinite(amount) and amount > 0):
        raise argparse.ArgumentTypeError("must be a number more than 0")
    return amount


def _backend_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--backend", choices=["claude", "codex"], default="claude", help="default %(default)s")
    p.add_argument("--model", help="model name passed to the CLI (default: the CLI's own default)")
    p.add_argument("--judge-model", help="model for the llm_judge scorer (default: --model)")
    p.add_argument("--backend-config", type=_path, help="JSON file overriding CLI flags (docs/CONFIGURATION.md)")


def _run_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--workers", type=int, default=EvolveOptions().workers, help="parallel agent runs")
    p.add_argument("--human-review", choices=["on", "off"],
                   help="override the suite's human_review setting (on: a person scores every result)")


@contextlib.contextmanager
def _file_log(path: Path) -> Iterator[None]:
    """Also log to `path`; the handler is closed afterwards (Windows locks open files)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(handler)
    try:
        yield
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()


def _backends(args: argparse.Namespace, budget: Budget | None = None):
    backend = make_backend(args.backend, args.model, args.backend_config, budget)
    separate = args.judge_model and args.judge_model != args.model  # the same model needs no second backend
    judge = make_backend(args.backend, args.judge_model, args.backend_config, budget) if separate else backend
    for one in {id(backend): backend, id(judge): judge}.values():
        detect = getattr(one, "detect", None)  # the CLI's version, so the arguments fit it (no model call)
        if detect:
            detect()
    return backend, judge


def _suite(args: argparse.Namespace, require_answers: bool = True, allow_empty: bool = False):
    human = getattr(args, "human_review", None)
    return load_suite(args.suite, require_answers, None if human is None else human == "on", allow_empty)


# ----- commands --------------------------------------------------------------------
def cmd_check(args: argparse.Namespace) -> int:
    print(f"wikiskill {__version__} on Python {platform.python_version()} ({platform.system()})")
    if sys.version_info < (3, 10):  # noqa: UP036 -- a clear message for users who start an old Python
        print("error: Python 3.10 or newer is required", file=sys.stderr)
        return EXIT_CONFIG
    if args.suite:
        suite = load_suite(args.suite, require_answers=False, allow_empty=True)
        counts = {s: len(suite.split(s)) for s in ("train", "val", "test")}
        print(f"suite '{suite.name}': {counts}, scorer={suite.scorer['type']}, human_review={suite.human_review}")
        if suite.tasks:
            load_suite(args.suite)  # strict check: answers present for the scorer
        else:
            print(f"  no tasks yet: they come from feedback (the first round starts at {FIRST_ROUND} rows)")
    backend, _ = _backends(args)
    exe = shutil.which(backend.config.command)
    print(f"backend {backend.name}: command {backend.config.command!r} -> {exe or 'NOT FOUND'}")
    if not exe:
        return EXIT_CONFIG
    for line in getattr(backend, "describe", list)():  # the version found and the arguments chosen for it
        print(f"  {line}")
    problem = getattr(backend, "unsupported", lambda: None)()
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_CONFIG
    if args.no_call:
        return 0
    reply = backend.complete("Reply with exactly the word OK and nothing else.")
    print(f"  complete(): {reply.strip()[:80]!r}")
    with tempfile.TemporaryDirectory(prefix="wikiskill-check-") as tmp:
        Path(tmp, "numbers.txt").write_text("17\n25\n", encoding="utf-8")
        result = backend.run_agent("Add the numbers in numbers.txt using a shell command and write the sum "
                                   "to a new file sum.txt. Give the sum inside <answer></answer>.", None, Path(tmp))
        written = Path(tmp, "sum.txt").read_text(encoding="utf-8", errors="replace").strip() \
            if Path(tmp, "sum.txt").is_file() else None
    answer = extract_answer(result.final_text)
    print(f"  run_agent(): ok={result.ok} answer={answer!r} sum.txt={written!r} (expected '42')"
          + (f" error={result.error}" if not result.ok else ""))
    if result.ok and written != "42":  # an agent without tools can still add 17 and 25 in its head
        print("error: sum.txt is missing or not 42: the agent may be unable to run commands or write files. "
              "A policy may forbid "
              "--permission-mode bypassPermissions; allow the tools in a backend config "
              "(docs/CONFIGURATION.md, section 3)", file=sys.stderr)
    return 0 if result.ok and answer.strip() == "42" and written == "42" else EXIT_ERROR


def cmd_evolve(args: argparse.Namespace) -> int:
    suite = _suite(args)
    backend, judge = _backends(args)
    ws = resolve_workspace(args.workspace)
    opts = EvolveOptions(iterations=args.iterations, workers=args.workers, seed=args.seed, max_turns=args.max_turns)
    with _file_log(ws.root / "run.log"):
        log.info("evolve: suite=%s backend=%s workspace=%s human_review=%s", suite.name, backend.name, ws.root,
                 suite.human_review)
        state = Evolution(suite, backend, ws, opts, judge).run()
    _print_status(state)
    print(f"\nskills: {ws.skills}\nwiki:   {ws.wiki}")
    return 0


def cmd_improve(args: argparse.Namespace) -> int:
    try:
        return _cmd_improve(args)
    except (HumanReviewPending, LockBusy):  # waiting for a person or another run is no failure
        raise
    except Exception as e:  # shown by the next feedback, so a failing background run is noticed
        record_failure(args.suite, str(e) or type(e).__name__)
        raise


def _cmd_improve(args: argparse.Namespace) -> int:
    suite = _suite(args, require_answers=False, allow_empty=True)  # checked strictly in _evolve_round
    ws = resolve_workspace(args.workspace)
    ws.init()
    shared = total_budget() if args.automatic else None  # all automatic runs together
    budget = Budget(ws.spend_path, args.daily_budget, shared) if args.daily_budget else None
    paused = False
    try:
        with ws.lock(wait=args.wait):
            if budget:
                budget.start_run()
            _improve(args, ws, suite, budget)
    except LockBusy as e:
        if not args.wait:
            raise
        print(f"{e}; that run will learn from the new feedback")
        return 0
    except BudgetExceeded as e:  # every finished stage is saved: the next run goes on from here
        paused = True
        if isinstance(e, UsageLimitReached) and budget:
            budget.pause()  # the CLI's limit, not the day's budget: the same run may go on today
        when = "after the limit resets" if isinstance(e, UsageLimitReached) else "of a new day"
        print(f"paused: {e}; improvement continues with the first feedback {when}")
    if args.export:  # also when there is nothing to do, so a missed or manual export is brought up to date
        for message in export_skills(ws.skills, args.export, suite.root):
            print(message)
    # feedback starts this same command later; a background run cannot stop for a person's scores
    if suite.human_review:
        save_settings(suite.root, None)
    elif not args.automatic:
        save_settings(suite.root, (args.workspace, args.min_new, _improve_args(args)), keep_error=paused)
    else:  # started by feedback: what the person saved (or removed) stays; only the error note changes
        saved = load_settings(suite.root)
        if saved:
            save_settings(suite.root, (saved["workspace"], saved["min_new"], saved["args"]), keep_error=paused)
    return 0


def _improve(args: argparse.Namespace, ws: Workspace, suite: Suite, budget: Budget | None) -> None:
    """Resume or start rounds until no round is left and too little feedback waits for a new one."""
    rounds = 0
    while True:  # feedback recorded during a round starts the next one right away
        state = ws.load_state()
        merged = merge_ready(suite, state, args.iterations, args.min_new)
        if merged:
            suite = _suite(args, require_answers=False, allow_empty=True)
        if not has_work(state, suite, args.iterations) or (state is None and not startable(suite)):
            break
        _evolve_round(args, ws, merged, budget)
        rounds += 1
    if not rounds:
        needed = args.min_new if ws.load_state() or startable(suite) else rows_to_start(suite)
        print(f"nothing to do: {len(pending(suite.root))} feedback row(s) pending; "
              f"a new round starts at {needed}")


def _improve_args(args: argparse.Namespace) -> list[str]:
    """The options of this `improve` that the automatic start passes again (paths made absolute)."""
    values = {"--backend": args.backend, "--model": args.model, "--judge-model": args.judge_model,
              "--backend-config": args.backend_config and args.backend_config.resolve(),
              "--workers": args.workers, "--human-review": args.human_review, "--iterations": args.iterations,
              "--export": args.export and args.export.resolve(), "--daily-budget": args.daily_budget}
    return [str(item) for flag, value in values.items() if value is not None for item in (flag, value)]


def _evolve_round(args: argparse.Namespace, ws: Workspace, merged: int, budget: Budget | None) -> None:
    suite = _suite(args)  # strict check now that the feedback is merged
    backend, judge = _backends(args, budget)
    opts = EvolveOptions(iterations=args.iterations, workers=args.workers, adopt_new_tasks=True)
    with _file_log(ws.root / "run.log"):
        log.info("improve: suite=%s workspace=%s merged_feedback=%d", suite.name, ws.root, merged)
        state = Evolution(suite, backend, ws, opts, judge).run(locked=True)
    _print_status(state)
    print(f"\nmerged feedback: {merged}\nskills: {ws.skills}")


def cmd_evaluate(args: argparse.Namespace) -> int:
    suite = _suite(args)
    backend, judge = _backends(args)
    skills_dir = resolve_workspace(args.workspace).skills if args.workspace else (None if args.no_skills else args.skills)
    if skills_dir is not None and not skills_dir.is_dir():
        raise FileNotFoundError(f"skills folder not found: {skills_dir}")
    with _file_log(args.out / "run.log"):
        report = evaluate(suite, backend, skills_dir, args.split, args.out, args.workers, judge)
    print(f"{report['split']}: mean score {report['mean_score']:.4f} over {report['n_tasks']} tasks "
          f"(skills: {', '.join(report['skills']) or 'none'})\nreport: {args.out / 'report.json'}")
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    result = compare_reports(args.report_a, args.report_b, args.iterations)
    print(json.dumps(result, indent=2))
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    suite = _suite(args, require_answers=False)
    backend, _ = _backends(args)
    splits = [s.strip() for s in args.splits.split(",") if s.strip()]
    sheet = collect(suite, backend, splits, args.out, args.workers)
    print(f"review sheet: {sheet}\nFill in verdict (OK/NG), corrected_answer for NG rows and optional "
          f"rubric_note, then run: python -m wikiskill review-apply {args.suite} {sheet}")
    return 0


def cmd_review_apply(args: argparse.Namespace) -> int:
    suite = load_suite(args.suite, require_answers=False)
    counts = apply_sheet(suite, args.sheet)
    print(f"updated {suite.tasks_path} (backup: {suite.tasks_path.name}.bak): {counts}")
    if counts["ng_without_correction"]:
        print("note: some NG rows have no corrected_answer; those tasks still have no reference answer.")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    if (args.suite / "suite.json").exists():
        raise ConfigError(f"{args.suite / 'suite.json'} already exists")
    if args.inputs is not None and not args.inputs.is_dir():
        raise FileNotFoundError(f"--inputs {args.inputs} is not a folder")
    if args.export and not args.workspace:
        raise ConfigError("--export needs --workspace")
    example = EXAMPLES[args.like]
    args.suite.mkdir(parents=True, exist_ok=True)
    shutil.copy2(str(example / "suite.json"), str(args.suite / "suite.json"))
    tasks = args.suite / "tasks.jsonl"  # the name the bundled examples use
    if not tasks.exists():
        tasks.write_text("", encoding="utf-8")
    files_dir = args.suite / "files"
    if args.inputs is not None:
        shutil.copytree(str(args.inputs), str(files_dir), dirs_exist_ok=True)
    files_dir.mkdir(exist_ok=True)
    files = sorted(p.relative_to(files_dir).as_posix() for p in files_dir.rglob("*") if p.is_file())
    print(f"created {args.suite} from {example}\ninput files ({len(files)}): {', '.join(files[:20])}"
          + (" ..." if len(files) > 20 else ""))
    if args.workspace:  # the settings a manual improve would save: feedback starts improve with them
        options = ["--export", str(args.export.resolve())] if args.export else []
        save_settings(args.suite, (args.workspace, MIN_NEW, options))
        print(f"next: edit suite.json; tasks come from feedback, and the first round starts by itself "
              f"after {FIRST_ROUND} rows (workspace: {args.workspace.resolve()})")
    else:
        print(f"next: edit suite.json and write tasks.jsonl (example tasks: {example / 'tasks.jsonl'})")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    root = args.root or work_root()
    found = sorted(root.glob("*/suite.json")) + sorted(root.glob("*/suite/suite.json"))
    if not found:
        print(f"no suites in {root}")
        return 0
    for suite_file in found:
        try:
            suite = load_suite(suite_file, require_answers=False, allow_empty=True)
        except (ConfigError, OSError, ValueError) as e:
            print(f"{suite_file.parent}: damaged ({e})")
            continue
        counts = "/".join(str(len(suite.split(s))) for s in ("train", "val", "test"))
        auto = "on" if (suite.root / AUTO).is_file() and not suite.human_review else "off"
        print(f"{suite.root}\n  name: {suite.name} | scorer: {suite.scorer['type']} | tasks train/val/test: {counts} "
              f"| feedback pending: {len(pending(suite.root)) if (suite.root / FEEDBACK).is_file() else 0} "
              f"| automatic: {auto}\n  task: {suite.task_description}")
    return 0


def cmd_feedback(args: argparse.Namespace) -> int:
    suite = load_suite(args.suite, require_answers=False, allow_empty=True)
    task_id, count = record_feedback(suite, args.prompt, args.verdict, args.output, args.correct, args.note,
                                     args.file)
    settings = load_settings(suite.root)
    needed = rows_needed(suite, settings)
    print(f"recorded {task_id}; {count} feedback row(s) wait for the next `improve` (a round starts at {needed})")
    if settings and settings.get("last_error"):
        error = settings["last_error"]
        print(f"warning: the last improve failed at {error.get('time')}: {error.get('message')} "
              f"(log: {background_log(settings)})")
    early = background_error(settings) if settings else ""
    if early:
        print(f"warning: the last background start wrote errors before improve opened its log: {early} "
              f"(details: {background_log(settings).with_name(BACKGROUND_ERR)})")
    if count < needed and not (settings and unfinished_round(settings, suite)):
        return 0
    if settings and not suite.human_review:
        try:
            paused = automatic_budget(settings).blocked()
            if not paused:
                start_improve(suite, settings)
        except (OSError, ValueError) as e:  # the row is recorded either way
            log.warning("could not start improve in the background: %s", e)
        else:
            print(f"paused: {paused}; improvement continues with the first feedback of a new day" if paused
                  else f"started: `improve` runs in the background (log: {background_log(settings)})")
            return 0
    print("ready: run `improve` to learn from them")  # never run before, human review, or the start failed
    return 0


def cmd_budget(args: argparse.Namespace) -> int:
    if args.total is not None:
        set_total_limit(args.total)
    budget = total_budget()
    day = budget.today()
    print(f"automatic runs today: ${day['usd']:.2f} of ${budget.limit:.2f} a day for all suites together "
          f"({day['runs']} run(s); ledger {budget.path}). Each suite also has its own limit (improve --daily-budget).")
    return 0


def cmd_forget(args: argparse.Namespace) -> int:
    suite = load_suite(args.suite, require_answers=False, allow_empty=True)
    print(forget(suite, None if args.last else args.id))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    ws = resolve_workspace(args.workspace)
    state = ws.load_state()
    if state is None:
        print(f"{args.workspace} has no state.json (not started)")
        return EXIT_CONFIG
    _print_status(state)
    print("active skills:", ", ".join(n for n, _ in load_skills(ws.skills)) or "(none)")
    return 0


def _print_status(state: Any) -> None:
    print(f"\nsuite {state['suite']} | baseline val {_fmt(state['baseline'])} | best val {_fmt(state['r_best'])} "
          f"| next iteration {state['iteration']} (stage {state['stage']})")
    for h in state["history"]:
        print(f"  iter {h['iteration']:>2}: {h['outcome']:<9} {h['action'] or '':<9} {h['target'] or '':<30} "
              f"val {_fmt(h['val_score'])}")


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:.4f}"


def cmd_export(args: argparse.Namespace) -> int:
    footer = feedback_footer(load_suite(args.suite, require_answers=False).root) if args.suite else ""
    copied = copy_skills(resolve_workspace(args.workspace).skills, args.dest, lambda target: args.force, footer)
    if not copied:
        print("no skills to export")
        return EXIT_CONFIG
    for name, target, written in copied:
        print(f"exported {name} -> {target}" if written else f"skip {name}: {target} exists (use --force to overwrite)")
    return 0
