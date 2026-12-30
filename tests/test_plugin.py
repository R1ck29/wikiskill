"""Plugin packaging: the skill launcher, the manifests and tools/integrate.py."""
import ast
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from tests.fakes import TempDirTest
from wikiskill import __version__
from wikiskill.util import write_json

REPO = Path(__file__).resolve().parent.parent
SKILL = REPO / "skills" / "wikiskill"
LAUNCHER = SKILL / "scripts" / "run_wikiskill.py"


OLD_PYTHON = (3, 6)
BUILTIN_GENERICS = {"list", "dict", "set", "frozenset", "tuple", "type"}


def old_python_problems(source):
    """Why `source` would not even import on the oldest Python the launcher supports ([] if it would)."""
    try:
        tree = ast.parse(source, feature_version=OLD_PYTHON)
    except SyntaxError as e:
        return [f"syntax newer than Python {OLD_PYTHON[0]}.{OLD_PYTHON[1]}: {e.msg} (line {e.lineno})"]
    annotations = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            annotations += [a.annotation for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
                                                   node.args.vararg, node.args.kwarg) if a and a.annotation]
            annotations += [node.returns] if node.returns else []
        elif isinstance(node, ast.AnnAssign):
            annotations.append(node.annotation)
    problems = []
    for annotation in annotations:
        for sub in ast.walk(annotation):
            if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                problems.append(f"line {sub.lineno}: `X | Y` annotation is evaluated at import; use typing.Optional / Union")
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id in BUILTIN_GENERICS:
            problems.append(f"line {node.lineno}: `{node.value.id}[...]` fails at import; use typing.{node.value.id.capitalize()}")
        elif isinstance(node, ast.ImportFrom) and node.module == "__future__" and any(n.name == "annotations" for n in node.names):
            problems.append(f"line {node.lineno}: `from __future__ import annotations` needs Python 3.7")
    return problems


def run(*argv, cwd=None):
    return subprocess.run([sys.executable, *map(str, argv)], cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8", timeout=120, check=False)


class LauncherTest(TempDirTest):
    def test_launcher_keeps_the_old_python_syntax(self):
        # ruff.toml switches FA100/UP off for this file; this test is what actually guards the promise in it
        self.assertEqual(old_python_problems(LAUNCHER.read_text(encoding="utf-8")), [])

    def test_old_python_check_catches_modern_syntax(self):
        self.assertTrue(old_python_problems("if (n := 1):\n    pass\n"))
        self.assertTrue(old_python_problems("from pathlib import Path\ndef f() -> Path | None:\n    return None\n"))
        self.assertTrue(old_python_problems("def f(x: list[str]):\n    return x\n"))
        self.assertTrue(old_python_problems("Items = list[str]\n"))
        self.assertTrue(old_python_problems("from __future__ import annotations\n"))
        self.assertEqual(old_python_problems("from typing import Optional\ndef f(x: Optional[int]):\n    return x\n"), [])

    def test_runs_package_from_repo_root(self):
        result = run(LAUNCHER, "--version", cwd=self.root)  # cwd outside the repo: no accidental import
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(__version__, result.stdout)

    def test_passes_exit_codes_through(self):
        result = run(LAUNCHER, "check", "--suite", self.root / "missing", "--no-call", cwd=self.root)
        self.assertEqual(result.returncode, 2)

    def test_prefers_package_inside_skill_folder(self):
        skill = self.root / "skill"
        shutil.copytree(SKILL, skill)
        shutil.copytree(REPO / "wikiskill", skill / "wikiskill", ignore=shutil.ignore_patterns("__pycache__"))
        (skill / "wikiskill" / "__init__.py").write_text('__version__ = "vendored-copy"\n', encoding="utf-8")
        result = run(skill / "scripts" / "run_wikiskill.py", "--version", cwd=self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("vendored-copy", result.stdout)

    def test_reports_missing_package(self):
        skill = self.root / "skill"
        shutil.copytree(SKILL, skill)
        result = run(skill / "scripts" / "run_wikiskill.py", "--version", cwd=self.root)
        self.assertEqual(result.returncode, 2)
        self.assertIn("wikiskill package was not found", result.stderr)

    def test_picks_the_newest_python3_minor_on_path(self):
        sys.path.insert(0, str(LAUNCHER.parent))
        self.addCleanup(sys.path.remove, str(LAUNCHER.parent))
        import run_wikiskill
        found = {"python3.10": "/x/python3.10", "python3.12": "/x/python3.12"}
        with mock.patch("shutil.which", found.get):
            self.assertEqual(run_wikiskill.newer_python(), "/x/python3.12")
        with mock.patch("shutil.which", {"python3.9": "/x/python3.9"}.get):  # below the supported minimum
            self.assertIsNone(run_wikiskill.newer_python())
        with mock.patch("shutil.which", lambda name: None):
            self.assertIsNone(run_wikiskill.newer_python())

    def test_old_python_without_a_newer_one_stops_with_a_message(self):
        sys.path.insert(0, str(LAUNCHER.parent))
        self.addCleanup(sys.path.remove, str(LAUNCHER.parent))
        import run_wikiskill
        with mock.patch.object(run_wikiskill.sys, "version_info", (3, 9, 6)), \
                mock.patch.object(run_wikiskill, "newer_python", lambda: None), \
                mock.patch.object(run_wikiskill, "find_package_root") as find, \
                mock.patch("sys.stderr") as err:
            self.assertEqual(run_wikiskill.main(), 2)
        find.assert_not_called()
        self.assertIn("Python 3.10 or newer", "".join(c.args[0] for c in err.write.call_args_list))

    def test_plugin_version_matches_the_package(self):
        manifest = json.loads((REPO / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], __version__)
        self.assertEqual(manifest["license"], "MIT")

    def test_marketplace_offers_only_the_wikiskill_skill(self):
        # skills/ also holds judgment skills for developing this repository; without this list the plugin loads them all
        marketplace = json.loads((REPO / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual([p.get("source") for p in marketplace["plugins"]], ["./"])
        self.assertEqual([p.get("skills") for p in marketplace["plugins"]], [["./skills/wikiskill"]])

    def test_frontmatter_and_launcher_reference(self):
        text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        front = text.split("---")[1]
        self.assertIn("name: wikiskill", front)
        self.assertIn("description:", front)
        self.assertIn('"${CLAUDE_SKILL_DIR}/scripts/run_wikiskill.py"', text)


class IntegrateTest(TempDirTest):
    def setUp(self):
        super().setUp()
        self.host = self.root / "harness"
        (self.host / ".claude-plugin").mkdir(parents=True)
        (self.host / ".claude-plugin" / "plugin.json").write_text('{"name": "harness"}', encoding="utf-8")

    def integrate(self, *argv):
        return run(REPO / "tools" / "integrate.py", *argv, cwd=self.root)

    def test_copy_is_self_contained(self):
        result = self.integrate(self.host)
        self.assertEqual(result.returncode, 0, result.stderr)
        dest = self.host / "skills" / "wikiskill"
        for path in ("LICENSE", "NOTICE", "SKILL.md", "scripts/run_wikiskill.py", "wikiskill/__init__.py",
                     "wikiskill/prompts/skill_proposer.md", "docs/SUITE_FORMAT.md", "examples/sales-analysis/suite.json"):
            self.assertTrue((dest / path).is_file(), path)
        for name in ("LICENSE", "NOTICE"):
            self.assertEqual((dest / name).read_bytes(), (REPO / name).read_bytes())
        self.assertFalse(list(dest.rglob("__pycache__")))
        moved = self.root / "elsewhere"  # the repository is not needed any more
        shutil.move(str(self.host), str(moved))
        launcher = moved / "skills" / "wikiskill" / "scripts" / "run_wikiskill.py"
        result = run(launcher, "check", "--suite", moved / "skills" / "wikiskill" / "examples" / "sales-analysis",
                     "--no-call", "--backend-config", self.backend_config(), cwd=self.root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def backend_config(self):
        path = self.root / "backend.json"
        write_json(path, {"claude": {"command": Path(sys.executable).name}})
        return path

    def test_refuses_to_overwrite_without_force(self):
        self.assertEqual(self.integrate(self.host).returncode, 0)
        result = self.integrate(self.host)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--force", result.stderr)
        self.assertEqual(self.integrate(self.host, "--force").returncode, 0)

    def test_a_failed_update_keeps_the_working_copy(self):
        sys.path.insert(0, str(REPO / "tools"))
        self.addCleanup(sys.path.remove, str(REPO / "tools"))
        import integrate
        dest = integrate.integrate(self.host)
        (dest / "SKILL.md").write_text("working copy", encoding="utf-8")
        real = shutil.copytree

        def fail_on_docs(src, dst, *args, **kw):
            if Path(src) == REPO / "docs":
                raise OSError("disk full")
            return real(src, dst, *args, **kw)
        with mock.patch("shutil.copytree", fail_on_docs), self.assertRaises(OSError):
            integrate.integrate(self.host, force=True)
        self.assertEqual((dest / "SKILL.md").read_text(encoding="utf-8"), "working copy")
        self.assertEqual(sorted(p.name for p in dest.parent.iterdir()), ["wikiskill"])  # no half copy left
        integrate.integrate(self.host, force=True)
        self.assertNotEqual((dest / "SKILL.md").read_text(encoding="utf-8"), "working copy")

    def test_a_failed_swap_puts_the_working_copy_back(self):
        sys.path.insert(0, str(REPO / "tools"))
        self.addCleanup(sys.path.remove, str(REPO / "tools"))
        import integrate
        dest = integrate.integrate(self.host)
        (dest / "SKILL.md").write_text("working copy", encoding="utf-8")
        real = Path.rename

        def busy(path, target):
            if Path(path).name == ".wikiskill.new":
                raise PermissionError("in use")
            return real(path, target)
        with mock.patch.object(Path, "rename", busy), self.assertRaises(PermissionError):
            integrate.integrate(self.host, force=True)
        self.assertEqual((dest / "SKILL.md").read_text(encoding="utf-8"), "working copy")
        self.assertEqual(sorted(p.name for p in dest.parent.iterdir()), ["wikiskill"])

    def test_tilde_means_the_home_folder(self):
        home = self.root / "home"
        (home / ".claude" / "skills").mkdir(parents=True)
        env = {"HOME": str(home), "USERPROFILE": str(home)}
        with mock.patch.dict("os.environ", env):
            result = subprocess.run([sys.executable, str(REPO / "tools" / "integrate.py"), "~/.claude/skills",
                                     "--skills-dir"], cwd=self.root, capture_output=True, text=True,
                                    encoding="utf-8", timeout=120, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((home / ".claude" / "skills" / "wikiskill" / "SKILL.md").is_file())
        self.assertFalse((self.root / "~").exists())

    def test_force_never_deletes_a_foreign_folder(self):
        foreign = self.host / "skills" / "wikiskill"
        foreign.mkdir(parents=True)
        (foreign / "SKILL.md").write_text("someone else's skill", encoding="utf-8")
        result = self.integrate(self.host, "--force")
        self.assertEqual(result.returncode, 2)
        self.assertEqual((foreign / "SKILL.md").read_text(encoding="utf-8"), "someone else's skill")

    def test_rejects_targets_inside_the_repository(self):
        for target in (REPO / "docs", REPO / "skills", REPO):
            result = self.integrate(target, "--skills-dir")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("inside this repository", result.stderr)
            self.assertFalse((target / "wikiskill" / "docs").exists())

    def test_rejects_a_linked_skills_folder_that_leads_into_the_repository(self):
        try:
            (self.host / "skills").symlink_to(REPO / "skills", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links are not available")
        result = self.integrate(self.host, "--force")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("inside this repository", result.stderr)
        self.assertTrue((REPO / "skills" / "wikiskill" / "SKILL.md").is_file())

    def test_project_folder_gets_the_skill_in_its_claude_folder(self):
        project = self.root / "project"
        (project / ".claude").mkdir(parents=True)
        result = self.integrate(project)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((project / ".claude" / "skills" / "wikiskill" / "SKILL.md").is_file())
        self.assertIn("check --no-call", result.stdout)

    def test_target_must_be_a_plugin_unless_skills_dir(self):
        skills = self.root / "my-skills"
        skills.mkdir()
        result = self.integrate(skills)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--skills-dir", result.stderr)
        self.assertEqual(self.integrate(skills, "--skills-dir").returncode, 0)
        self.assertTrue((skills / "wikiskill" / "wikiskill" / "cli.py").is_file())


if __name__ == "__main__":
    unittest.main()
