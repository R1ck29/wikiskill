import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.fakes import FakeBackend
from wikiskill.config import load_suite
from wikiskill.evaluate import evaluate, paired_bootstrap
from wikiskill.evolve import Evolution, EvolveOptions
from wikiskill.review import apply_sheet, collect
from wikiskill.scoring import HumanReviewPending, read_review_rows, write_review_sheet
from wikiskill.util import append_text, read_text
from wikiskill.workspace import Workspace


def write_suite(root: Path, human_review: bool = False, with_answers: bool = True) -> Path:
    tasks = [{"id": f"t{i}", "split": "train", "prompt": f"Sales question {i}"} for i in range(1, 5)]
    tasks += [{"id": f"v{i}", "split": "val", "prompt": f"Val question {i}"} for i in range(1, 3)]
    tasks += [{"id": f"x{i}", "split": "test", "prompt": f"Test question {i}"} for i in range(1, 3)]
    for t in tasks:
        if with_answers:
            t["answer"] = "TOTAL"
    root.mkdir(parents=True, exist_ok=True)
    (root / "tasks.jsonl").write_text("\n".join(json.dumps(t) for t in tasks) + "\n", encoding="utf-8")
    (root / "suite.json").write_text(json.dumps({
        "name": "sales", "task_description": "sales questions", "tasks": "tasks.jsonl",
        "system_prompt": "Answer.\n{skill_section}", "scorer": {"type": "exact"}, "human_review": human_review,
    }), encoding="utf-8")
    return root


class EvolveLoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.opts = EvolveOptions(iterations=4, workers=2)

    def test_reject_then_accept_then_early_stop(self):
        suite = load_suite(write_suite(self.root / "suite"))
        ws = Workspace(self.root / "ws")
        state = Evolution(suite, FakeBackend(), ws, self.opts).run()
        self.assertEqual(state["baseline"], 0.0)
        self.assertEqual([h["outcome"] for h in state["history"]], ["rejected", "accepted"])
        self.assertEqual(state["r_best"], 1.0)
        self.assertEqual(state["iteration"], 3)  # stopped early: R_best = 1.0
        self.assertEqual(sorted(p.name for p in ws.skills.iterdir()), ["report-total"])  # rejected skill rolled back
        impact = (ws.wiki / "skill-impact.md").read_text(encoding="utf-8")
        self.assertIn("## Iteration 1 - REJECTED", impact)
        self.assertIn("+name: be-careful", impact)  # full diff of the rejected proposal is kept
        self.assertIn("## Iteration 2 - ACCEPTED", impact)
        self.assertIn("Patterns: partial-answers.md", impact)  # PURPOSE.md of the proposal is kept
        self.assertTrue((ws.wiki / "patterns" / "partial-answers.md").is_file())  # wiki kept after rejection
        purpose = (ws.skills / "report-total" / "PURPOSE.md").read_text(encoding="utf-8")
        self.assertIn("Iteration 2: create accepted by validation gating (0.0000 -> 1.0000)", purpose)
        logs = (ws.wiki / "logs.md").read_text(encoding="utf-8")
        self.assertEqual(logs.count("## Iteration "), 2)
        self.assertTrue((ws.raw_dir(1) / "traces" / "t1.md").is_file())
        self.assertIn("Outcome: FAIL", (ws.raw_dir(1) / "traces" / "t1.md").read_text(encoding="utf-8"))

    def test_resume_after_crash_does_not_repeat_work(self):
        suite = load_suite(write_suite(self.root / "suite"))
        ws = Workspace(self.root / "ws")
        backend = FakeBackend(crash_proposer_once=True)
        with self.assertRaises(RuntimeError):
            Evolution(suite, backend, ws, self.opts).run()
        self.assertEqual(ws.load_state()["stage"], "propose")
        calls_before = backend.agent_calls
        state = Evolution(suite, backend, ws, self.opts).run()
        self.assertEqual([h["outcome"] for h in state["history"]], ["rejected", "accepted"])
        logs = (ws.wiki / "logs.md").read_text(encoding="utf-8")
        self.assertEqual(logs.count("## Iteration 1\n"), 1)  # maintainer not re-run on resume
        # resume re-used iteration 1 train rollouts: only val(2) + iter 2 train(4) + val(2) ran again
        self.assertEqual(backend.agent_calls - calls_before, 8)

    def test_a_round_continued_on_another_model_scores_its_best_again(self):
        suite = load_suite(write_suite(self.root / "suite"))
        ws = Workspace(self.root / "ws")
        with self.assertRaises(RuntimeError):
            Evolution(suite, FakeBackend(crash_proposer_once=True), ws, self.opts).run()
        other = FakeBackend()
        other.name = "other-model"
        with self.assertLogs("wikiskill.evolve", "INFO") as logs:
            state = Evolution(suite, other, ws, self.opts).run()
        self.assertIn("backend changed from fake to other-model", "\n".join(logs.output))
        self.assertTrue(ws.stage_dir("iter_001_rescore_val").is_dir())  # val scored on the new model first
        self.assertEqual(state["backend"], "other-model")
        self.assertEqual([h["outcome"] for h in state["history"]], ["rejected", "accepted"])
        calls = other.agent_calls
        Evolution(suite, other, ws, self.opts).run()  # same model again: nothing re-scored
        self.assertEqual(other.agent_calls, calls)

    def test_a_round_resumed_at_commit_on_another_model_scores_its_best_before_the_next_gate(self):
        suite = load_suite(write_suite(self.root / "suite"))
        ws = Workspace(self.root / "ws")
        with mock.patch("wikiskill.evolve._record_skill_impact", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            Evolution(suite, FakeBackend(), ws, self.opts).run()
        self.assertEqual(ws.load_state()["stage"], "commit")
        other = FakeBackend()
        other.name = "other-model"
        state = Evolution(suite, other, ws, self.opts).run()
        self.assertFalse(ws.stage_dir("iter_001_rescore_val").exists())  # iteration 1 was gated already
        self.assertTrue(ws.stage_dir("iter_002_rescore_val").is_dir())  # re-scored before iteration 2
        self.assertEqual((state["backend"], [h["outcome"] for h in state["history"]]),
                         ("other-model", ["rejected", "accepted"]))

    def test_human_review_pauses_and_can_be_switched_off(self):
        suite_dir = write_suite(self.root / "suite", human_review=True, with_answers=False)
        ws = Workspace(self.root / "ws")
        with self.assertRaises(HumanReviewPending) as pending:
            Evolution(load_suite(suite_dir), FakeBackend(), ws, self.opts).run()
        sheet = pending.exception.sheet
        self.assertEqual(sheet.name, "baseline_val.csv")
        rows = read_review_rows(sheet)
        for row in rows:
            row["verdict"] = "NG"
        write_review_sheet(sheet, rows)
        with self.assertRaises(HumanReviewPending) as pending:
            Evolution(load_suite(suite_dir), FakeBackend(), ws, self.opts).run()
        self.assertEqual(pending.exception.sheet.name, "iter_001_train.csv")
        # switch human review off: add reference answers and continue automatically
        write_suite(self.root / "suite", human_review=False, with_answers=True)
        state = Evolution(load_suite(suite_dir), FakeBackend(), ws, self.opts).run()
        self.assertEqual(state["r_best"], 1.0)

    def test_evaluate_compare_and_hybrid_review(self):
        suite_dir = write_suite(self.root / "suite", with_answers=False)
        suite = load_suite(suite_dir, require_answers=False)
        sheet = collect(suite, FakeBackend(), ["train", "val", "test"], self.root / "review", workers=2)
        rows = read_review_rows(sheet)
        for row in rows:
            row["verdict"], row["corrected_answer"] = "NG", "TOTAL"
        rows[0]["rubric_note"] = "合計行を答える"
        write_review_sheet_hybrid(sheet, rows)
        counts = apply_sheet(suite, sheet)
        self.assertEqual(counts["answer_from_correction"], 8)
        self.assertTrue((suite_dir / "tasks.jsonl.bak").is_file())
        suite = load_suite(suite_dir)  # answers now present -> automatic scoring works
        self.assertIn("合計行", suite.tasks[0].rubric)
        ws = Workspace(self.root / "ws")
        Evolution(suite, FakeBackend(), ws, self.opts).run()
        base = evaluate(suite, FakeBackend(), None, "test", self.root / "eval_base", 2)
        tuned = evaluate(suite, FakeBackend(), ws.skills, "test", self.root / "eval_skills", 2)
        self.assertEqual((base["mean_score"], tuned["mean_score"]), (0.0, 1.0))
        result = paired_bootstrap(base["scores"], tuned["scores"])
        self.assertEqual(result["difference_b_minus_a"], 1.0)
        self.assertEqual(result["p_value"], 0.0)

    def test_evaluate_reruns_when_skills_change(self):
        suite = load_suite(write_suite(self.root / "suite"))
        ws = Workspace(self.root / "ws")
        Evolution(suite, FakeBackend(), ws, self.opts).run()
        out = self.root / "eval"
        self.assertEqual(evaluate(suite, FakeBackend(), None, "test", out, 1)["mean_score"], 0.0)
        self.assertEqual(evaluate(suite, FakeBackend(), ws.skills, "test", out, 1)["mean_score"], 1.0)
        backend = FakeBackend()
        evaluate(suite, backend, ws.skills, "test", out, 1)
        self.assertEqual(backend.agent_calls, 0)  # identical prompt and skills: cache reused

    def test_interrupted_skills_swap_resumes(self):
        suite = load_suite(write_suite(self.root / "suite"))
        ws = Workspace(self.root / "ws")
        evo = Evolution(suite, FakeBackend(), ws, self.opts)
        real_copytree = __import__("shutil").copytree
        calls = {"n": 0}

        def crash_on_swap(src, dst, *a, **kw):
            if Path(dst) == ws.skills and calls["n"] == 0:
                calls["n"] += 1
                raise KeyboardInterrupt  # power cut after skills/ was deleted
            return real_copytree(src, dst, *a, **kw)

        from unittest import mock
        with mock.patch("wikiskill.evolve.shutil.copytree", crash_on_swap), self.assertRaises(KeyboardInterrupt):
            evo.run()
        state = Evolution(suite, FakeBackend(), ws, self.opts).run()
        self.assertEqual([h["outcome"] for h in state["history"]], ["rejected", "accepted"])
        self.assertTrue((ws.skills / "report-total" / "SKILL.md").is_file())

    def test_changed_task_ids_are_refused(self):
        suite_dir = write_suite(self.root / "suite")
        ws = Workspace(self.root / "ws")
        Evolution(load_suite(suite_dir), FakeBackend(), ws, EvolveOptions(iterations=1, workers=1)).run()
        with open(suite_dir / "tasks.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"id": "t9", "split": "train", "prompt": "new", "answer": "TOTAL"}) + "\n")
        with self.assertRaises(ValueError):
            Evolution(load_suite(suite_dir), FakeBackend(), ws, self.opts).run()

    def finished_run_then_new_task(self, **task):
        """Evolve one iteration, then add a task: returns (suite_dir, workspace, options that adopt it)."""
        suite_dir = write_suite(self.root / "suite")
        ws = Workspace(self.root / "ws")
        Evolution(load_suite(suite_dir), FakeBackend(), ws, EvolveOptions(iterations=1, workers=1)).run()
        with open(suite_dir / "tasks.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"prompt": "new", **task}) + "\n")
        return suite_dir, ws, EvolveOptions(iterations=1, workers=1, adopt_new_tasks=True)

    def test_changed_task_ids_start_a_new_round_when_adopted(self):
        suite_dir, ws, opts = self.finished_run_then_new_task(id="v9", split="val", answer="OTHER")  # never solved
        state = Evolution(load_suite(suite_dir), FakeBackend(), ws, opts).run()
        self.assertEqual([h["outcome"] for h in state["history"]], ["rejected", "new_tasks", "accepted"])
        self.assertEqual((state["round_start"], state["iteration"], state["baseline"]), (2, 3, 0.0))
        self.assertAlmostEqual(state["r_best"], 2 / 3)  # gated against the re-measured score (0.0)
        self.assertTrue((ws.runs / "iter_002_new_tasks_val").is_dir())
        self.assertIn("## Round 2: tasks updated before iteration 2", read_text(ws.wiki / "skill-impact.md"))

    def test_an_interrupted_re_measure_resumes_and_records_once(self):
        suite_dir, ws, opts = self.finished_run_then_new_task(id="v9", split="val", answer="OTHER")
        real = Evolution._score_split

        def crash(evo, split, skills, label, stage_dir):
            if label.endswith("_new_tasks_val"):
                raise KeyboardInterrupt
            return real(evo, split, skills, label, stage_dir)

        with mock.patch.object(Evolution, "_score_split", crash), self.assertRaises(KeyboardInterrupt):
            Evolution(load_suite(suite_dir), FakeBackend(), ws, opts).run()
        state = Evolution(load_suite(suite_dir), FakeBackend(), ws, opts).run()
        self.assertEqual([h["outcome"] for h in state["history"]], ["rejected", "new_tasks", "accepted"])
        self.assertEqual(read_text(ws.wiki / "skill-impact.md").count("tasks updated before"), 1)

    def test_rounds_at_the_same_iteration_are_recorded_separately(self):
        suite_dir = write_suite(self.root / "suite")
        ws = Workspace(self.root / "ws")
        opts = EvolveOptions(iterations=2, workers=1, adopt_new_tasks=True)
        Evolution(load_suite(suite_dir), FakeBackend(), ws, opts).run()  # rejected, then accepted: val 1.0
        for task_id, split in (("v9", "val"), ("t9", "train")):  # solved at once: the round runs no iteration
            with open(suite_dir / "tasks.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"id": task_id, "split": split, "prompt": "new", "answer": "TOTAL"}) + "\n")
            state = Evolution(load_suite(suite_dir), FakeBackend(), ws, opts).run()
        self.assertEqual([h["outcome"] for h in state["history"]], ["rejected", "accepted", "new_tasks", "new_tasks"])
        impact = read_text(ws.wiki / "skill-impact.md")
        self.assertIn("## Round 2: tasks updated before iteration 3", impact)
        self.assertIn("## Round 3: tasks updated before iteration 3", impact)

    def test_tasks_changed_mid_iteration_are_refused(self):
        suite_dir, ws, opts = self.finished_run_then_new_task(id="t9", split="train", answer="TOTAL")
        ws.raw_dir(2).mkdir(parents=True)  # iteration 2 had already rolled out with the old tasks
        with self.assertRaisesRegex(ValueError, "middle of iteration 2"):
            Evolution(load_suite(suite_dir), FakeBackend(), ws, opts).run()

    def test_interrupted_wiki_backup_is_not_restored(self):
        from wikiskill.evolve import _copy_atomic
        src, dst = self.root / "wiki", self.root / "backup"
        (src / "patterns").mkdir(parents=True)
        (src / "index.md").write_text("index", encoding="utf-8")
        partial = self.root / "backup.partial"
        partial.mkdir()  # left over from a copy that was interrupted
        _copy_atomic(src, dst)
        self.assertEqual((dst / "index.md").read_text(encoding="utf-8"), "index")
        self.assertFalse(partial.exists())

    def test_interrupted_maintenance_restores_the_earlier_wiki_before_it_reruns(self):
        from wikiskill import maintainer
        suite = load_suite(write_suite(self.root / "suite"))
        ws = Workspace(self.root / "ws")
        seen = []  # the wiki as each maintenance attempt found it

        def wiki_files():
            return {p.relative_to(ws.wiki).as_posix(): read_text(p) for p in ws.wiki.rglob("*.md")}

        def recording_maintainer(*args):
            seen.append(wiki_files())
            return maintainer.run_maintainer(*args)

        def stop_before_log(path, text):
            if path.name == "logs.md" and "## Iteration 2\n" in text:
                raise KeyboardInterrupt  # the pattern page was already edited
            append_text(path, text)

        with mock.patch("wikiskill.evolve.run_maintainer", recording_maintainer):
            with mock.patch("wikiskill.maintainer.append_text", stop_before_log), \
                    self.assertRaises(KeyboardInterrupt):
                Evolution(suite, FakeBackend(), ws, self.opts).run()
            self.assertEqual(ws.load_state()["stage"], "maintain")
            self.assertNotEqual(wiki_files(), seen[1])  # not restored when it stops, only on resume
            state = Evolution(suite, FakeBackend(), ws, self.opts).run()
        self.assertEqual(len(seen), 3)  # iteration 1, iteration 2 (interrupted), iteration 2 again
        self.assertEqual(seen[2], seen[1])
        self.assertIn("## Iteration 1 - REJECTED", seen[2]["skill-impact.md"])  # earlier iterations are kept
        page = read_text(ws.wiki / "patterns" / "partial-answers.md")
        self.assertEqual(page.count("## Update (iteration 2)"), 1)  # the half-done edit is not applied twice
        self.assertEqual([h["outcome"] for h in state["history"]], ["rejected", "accepted"])

    def test_review_apply_twice_keeps_original_backup(self):
        suite_dir = write_suite(self.root / "suite", with_answers=False)
        suite = load_suite(suite_dir, require_answers=False)
        original = (suite_dir / "tasks.jsonl").read_text(encoding="utf-8")
        sheet = collect(suite, FakeBackend(), ["train"], self.root / "review", workers=1)
        rows = read_review_rows(sheet)
        rows[0].update(verdict="OK", rubric_note="合計を答える")
        rows[1].update(verdict="OK", agent_answer="(failed) timeout")
        write_review_sheet_hybrid(sheet, rows)
        first = apply_sheet(suite, sheet)
        second = apply_sheet(suite, sheet)
        self.assertEqual((first["answer_from_ok"], first["rubric_added"]), (1, 1))
        self.assertEqual(second["rubric_added"], 0)
        self.assertEqual((suite_dir / "tasks.jsonl.bak").read_text(encoding="utf-8"), original)
        task = load_suite(suite_dir, require_answers=False).tasks
        self.assertEqual(task[0].rubric, "合計を答える")
        self.assertIsNone(task[1].answer)  # a failed run's text is never taken as the answer

    def test_needs_train_and_val(self):
        suite_dir = write_suite(self.root / "suite")
        lines = [x for x in (suite_dir / "tasks.jsonl").read_text(encoding="utf-8").splitlines() if '"val"' not in x]
        (suite_dir / "tasks.jsonl").write_text("\n".join(lines), encoding="utf-8")
        with self.assertRaises(ValueError):
            Evolution(load_suite(suite_dir), FakeBackend(), Workspace(self.root / "ws"), self.opts)


def write_review_sheet_hybrid(path, rows):
    import csv
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    unittest.main()
