"""Offline loop test: a fake executor and fake QA stand in for Claude Code and the QA engine."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.dont_write_bytecode = True
import refine

# Renders "edit.mp4"; the candidate is "better" when its skill text carries the marker.
EXECUTOR = r"""
import json, pathlib, sys
ws, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
assert "Source footage" in sys.stdin.read()
good = "cut the breath" in (ws / ".claude/skills/demo/SKILL.md").read_text()
(out / "edit.mp4").write_text("good" if good else "bad")
print(json.dumps({"type": "result", "total_cost_usd": 0.5}))
"""
QA = r"""
import json, pathlib, sys
video = pathlib.Path(sys.argv[1])
good = video.read_text() == "good"
report = pathlib.Path("_qa") / video.stem
report.mkdir(parents=True)
(report / "qa-report.json").write_text(json.dumps({"verdict": "PASS" if good else "FAIL",
                                                   "summary": {"HIGH": 0 if good else 1}}))
"""


class LoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="skill-refine-")
        root = Path(self.tmp.name)
        self.pack = root / "pack"
        (self.pack / ".claude/skills/demo").mkdir(parents=True)
        (self.pack / ".claude/skills/demo/SKILL.md").write_text("---\nname: demo\n---\nTrim pauses.\n")
        (self.pack / ".claude/skills/skill-refine").mkdir()
        (self.pack / ".claude/skills/skill-refine/LESSONS.md").write_text("# Lessons\n")
        (self.pack / "tools").mkdir()
        self.saved = refine.PACK, refine.SKILLS, refine.LESSONS
        refine.PACK, refine.SKILLS = self.pack, self.pack / ".claude/skills"
        refine.LESSONS = refine.SKILLS / "skill-refine/LESSONS.md"
        (root / "exec.py").write_text(EXECUTOR)
        (root / "qa.py").write_text(QA)
        self.task = root / "task.json"
        self.task.write_text(json.dumps({
            "id": "demo-recut", "request": "Recut this reel.", "source": "/media/clip.mov",
            "executor": [sys.executable, str(root / "exec.py"), "{ws}", "{out}"],
            "qa": [sys.executable, str(root / "qa.py"), "{video}"]}))
        self.run_dir = root / "projects/demo/_refine/r1"

    def tearDown(self):
        refine.PACK, refine.SKILLS, refine.LESSONS = self.saved
        self.tmp.cleanup()

    def test_full_loop_adopts_the_better_candidate(self):
        run = str(self.run_dir)
        refine.main(["init", run, "--task", str(self.task), "--k", "2"])
        skill = self.run_dir / "cand-2/skills/demo/SKILL.md"
        skill.write_text(skill.read_text() + "Always cut the breath before a hard cut.\n")
        refine.main(["probe", run, "--jobs", "3"])
        data = refine.load(run)
        self.assertEqual(data["probes"]["base"]["renders"][0]["verdict"], "FAIL")
        self.assertEqual(data["probes"]["cand-2"]["renders"][0]["verdict"], "PASS")
        self.assertEqual(data["probes"]["cand-2"]["cost_usd"], 0.5)
        refine.main(["compare", run, "--seed", "7"])
        anon = {label: a for a, label in refine.load(run)["blind"].items()}["cand-2"]
        self.assertEqual((self.run_dir / "compare" / anon / "edit.mp4").read_text(), "good")
        with self.assertRaises(SystemExit):
            refine.main(["adopt", run, "--pick", anon])  # no lesson given
        refine.main(["adopt", run, "--pick", anon, "--cue", "breath before a cut",
                     "--lesson", "trim the inhale", "--evidence", "QA FAIL to PASS"])
        self.assertIn("cut the breath", (self.pack / ".claude/skills/demo/SKILL.md").read_text())
        self.assertIn("adopted cand-2", refine.LESSONS.read_text())
        with self.assertRaises(SystemExit):
            refine.main(["adopt", run, "--pick", anon, "--cue", "x", "--lesson", "x", "--evidence", "x"])

    def test_run_inside_the_pack_is_refused(self):
        with self.assertRaises(SystemExit):
            refine.main(["init", str(self.pack / "outputs/r1"), "--task", str(self.task)])

    def test_adopt_requires_a_blind_compare(self):
        run = str(self.run_dir)
        refine.main(["init", run, "--task", str(self.task), "--k", "1"])
        with self.assertRaises(SystemExit):
            refine.main(["adopt", run, "--pick", "A", "--cue", "x", "--lesson", "x", "--evidence", "x"])

    def test_conflicting_picks_change_nothing(self):
        run = str(self.run_dir)
        refine.main(["init", run, "--task", str(self.task), "--k", "2"])
        for i, text in ((1, "one"), (2, "two")):
            (self.run_dir / f"cand-{i}/skills/demo/SKILL.md").write_text(f"---\nname: demo\n---\n{text}\n")
        refine.main(["probe", run])
        refine.main(["compare", run, "--seed", "1"])
        anon = {label: a for a, label in refine.load(run)["blind"].items()}
        with self.assertRaises(SystemExit):
            refine.main(["adopt", run, "--pick", anon["cand-1"], anon["cand-2"],
                         "--cue", "x", "--lesson", "x", "--evidence", "x"])
        self.assertIn("Trim pauses.", (self.pack / ".claude/skills/demo/SKILL.md").read_text())
        self.assertIsNone(refine.load(run)["adopted"])


if __name__ == "__main__":
    unittest.main()
