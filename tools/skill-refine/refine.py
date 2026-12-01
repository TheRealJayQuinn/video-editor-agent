#!/usr/bin/env python3
"""Propose-Probe-Compose for this pack's skills, adapted from Harness2 (arXiv 2610.14224).

  init     snapshot .claude/skills as `base` and K editable candidate copies
  probe    run the same edit request once per harness in an isolated workspace, then QA it
  compare  shuffle the probes behind anonymous ids and print the evidence table
  adopt    unblind the pick, apply its skill diff to the pack, append the lesson

The run directory holds media, so it belongs in the projects directory, never in this repo.
Proposing edits and choosing between probes are judgment calls made by the session (see
.claude/skills/skill-refine/SKILL.md); this file is only the deterministic plumbing.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import time

PACK = Path(__file__).resolve().parents[2]
SKILLS = PACK / ".claude" / "skills"
LESSONS = SKILLS / "skill-refine" / "LESSONS.md"
EXECUTOR = ["claude", "-p", "--dangerously-skip-permissions", "--output-format", "stream-json", "--verbose"]
QA = ["npm", "--prefix", str(PACK / "tools" / "video-qa"), "run", "qa:video", "--", "--video", "{video}"]
PROMPT = """{request}

Source footage: {source}
Write every deliverable render into {out} and nothing else there.
This is an unattended probe run: do not publish to a review canvas, do not ask questions,
and finish with the render on disk."""


def load(run):
    return json.loads((Path(run) / "run.json").read_text(encoding="utf-8"))


def save(run, data):
    (Path(run) / "run.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def fill(argv, **values):
    return [arg.format(**values) for arg in argv]


def labels(data):
    return ["base"] + [f"cand-{i}" for i in range(1, data["k"] + 1)]


def cmd_init(args):
    run = Path(args.run).resolve()
    if run.is_relative_to(PACK):
        sys.exit("refuse: the run directory holds media; put it in the projects directory")
    if (run / "run.json").exists():
        sys.exit(f"refuse: {run} already holds a run")
    task = json.loads(Path(args.task).read_text(encoding="utf-8"))
    for key in ("id", "request", "source"):
        if not task.get(key):
            sys.exit(f"task file needs `{key}`")
    data = {"task": task, "k": args.k, "skills": str(SKILLS), "probes": {}, "adopted": None}
    for label in labels(data):
        shutil.copytree(SKILLS, run / label / "skills", symlinks=True)
        if label != "base":
            (run / label / "NOTES.md").write_text(
                "# Edits in this candidate\n\nFor each edit: the file, the change, and the moment "
                "in a render, QA report or reviewer note that motivated it.\n", encoding="utf-8")
    save(run, data)
    print(f"Edit the skills under {run}/cand-*/skills/, record why in each NOTES.md, then probe.")


def workspace(run, label):
    """A pack checkout whose .claude/skills is the candidate and everything else is shared."""
    ws = run / label / "ws"
    if ws.exists():
        shutil.rmtree(ws)
    shutil.copytree(run / label / "skills", ws / ".claude" / "skills", symlinks=True)
    for entry in PACK.iterdir():
        if entry.name not in (".claude", ".git"):
            (ws / entry.name).symlink_to(entry)
    return ws


def probe_one(run, data, label):
    task = data["task"]
    ws = workspace(run, label)
    out = run / label / "out"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir()
    values = {"source": task["source"], "out": str(out), "ws": str(ws)}
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    started = time.monotonic()
    with (run / label / "trajectory.jsonl").open("w") as stdout, (run / label / "stderr.log").open("w") as stderr:
        result = subprocess.run(fill(task.get("executor", EXECUTOR), **values), cwd=ws, env=env,
                                input=PROMPT.format(request=task["request"], **values),
                                stdout=stdout, stderr=stderr, text=True,
                                timeout=task.get("timeout_s", 3600))
    record = {"rc": result.returncode, "wall_s": round(time.monotonic() - started, 1),
              "cost_usd": trajectory_cost(run / label / "trajectory.jsonl"), "renders": []}
    for video in sorted(out.glob(task.get("deliverable_glob", "*.mp4"))):
        qa = subprocess.run(fill(task.get("qa", QA), video=str(video)), cwd=out, env=env,
                            capture_output=True, text=True)
        report = out / "_qa" / video.stem / "qa-report.json"
        parsed = json.loads(report.read_text(encoding="utf-8")) if report.is_file() else {}
        record["renders"].append({"file": video.name, "qa_rc": qa.returncode,
                                  "verdict": parsed.get("verdict", "NO_REPORT"),
                                  "issues": parsed.get("summary", {})})
    return label, record


def trajectory_cost(path):
    cost = 0.0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            cost = float(event.get("total_cost_usd") or 0.0)
    return cost


def cmd_probe(args):
    run = Path(args.run).resolve()
    data = load(run)
    todo = args.only or labels(data)
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for label, record in pool.map(lambda l: probe_one(run, data, l), todo):
            data["probes"][label] = record
            save(run, data)
            verdicts = ", ".join(r["verdict"] for r in record["renders"]) or "no render"
            print(f"{label}: rc={record['rc']} {record['wall_s']}s ${record['cost_usd']:.2f} -> {verdicts}")


def cmd_compare(args):
    run = Path(args.run).resolve()
    data = load(run)
    done = sorted(data["probes"])
    random.Random(args.seed).shuffle(done)
    key = {chr(ord("A") + i): label for i, label in enumerate(done)}
    (run / "compare").mkdir(exist_ok=True)
    (run / "compare" / "key.json").write_text(json.dumps(key, indent=2) + "\n", encoding="utf-8")
    data["blind"] = key
    save(run, data)
    print("Blind ids. Watch each render before you read the numbers; do not open key.json.\n")
    for anon, label in key.items():
        record = data["probes"][label]
        print(f"{anon}: rc={record['rc']} {record['wall_s']}s ${record['cost_usd']:.2f}")
        shown = run / "compare" / anon
        if shown.is_symlink():
            shown.unlink()
        shown.symlink_to(run / label / "out")  # the printed path must not name the label
        for render in record["renders"]:
            issues = " ".join(f"{k}={v}" for k, v in render["issues"].items() if v) or "none"
            print(f"   {shown / render['file']}  {render['verdict']}  issues: {issues}")
        if not record["renders"]:
            print("   no render")


def cmd_adopt(args):
    run = Path(args.run).resolve()
    data = load(run)
    if data.get("adopted"):
        sys.exit("refuse: this run already adopted a harness")
    if "blind" not in data:
        sys.exit("refuse: run compare first so the pick is made blind")
    lesson = {k: getattr(args, k).strip() for k in ("cue", "lesson", "evidence")}
    if not all(lesson.values()):
        sys.exit("adopt needs --cue, --lesson and --evidence, even when the pick is base")
    picks = [data["blind"][anon] for anon in args.pick]
    diffs = [subprocess.run(["git", "diff", "--no-index", "--binary", "base/skills", f"{label}/skills"],
                            cwd=run, capture_output=True, text=True).stdout
             for label in picks if label != "base"]
    if any(diffs):
        # One patch file, so git applies every pick or none of them.
        patch = run / "compare" / "adopt.patch"
        patch.write_text("".join(diffs), encoding="utf-8")
        applied = subprocess.run(["git", "apply", "-p3", "--directory=.claude/skills", str(patch)],
                                 cwd=PACK, capture_output=True, text=True)
        if applied.returncode:
            sys.exit(f"the picks did not apply cleanly; nothing changed or recorded.\n{applied.stderr}")
    data["adopted"] = {"picks": picks, **lesson}
    save(run, data)
    entry = (f"\n## {date.today().isoformat()} · {data['task']['id']} · adopted {', '.join(picks)}\n"
             f"- cue: {lesson['cue']}\n- lesson: {lesson['lesson']}\n- evidence: {lesson['evidence']}\n")
    with LESSONS.open("a", encoding="utf-8") as stream:
        stream.write(entry)
    print(f"Adopted {', '.join(picks)}. Lesson appended to {LESSONS.relative_to(PACK)}. Review `git diff`.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("init")
    p.add_argument("run")
    p.add_argument("--task", required=True)
    p.add_argument("--k", type=int, default=2)
    p = sub.add_parser("probe")
    p.add_argument("run")
    p.add_argument("--only", nargs="+")
    p.add_argument("--jobs", type=int, default=1)
    p = sub.add_parser("compare")
    p.add_argument("run")
    p.add_argument("--seed", type=int)
    p = sub.add_parser("adopt")
    p.add_argument("run")
    p.add_argument("--pick", nargs="+", required=True)
    for name in ("cue", "lesson", "evidence"):
        p.add_argument(f"--{name}", default="")
    args = parser.parse_args(argv)
    {"init": cmd_init, "probe": cmd_probe, "compare": cmd_compare, "adopt": cmd_adopt}[args.command](args)


if __name__ == "__main__":
    main()
