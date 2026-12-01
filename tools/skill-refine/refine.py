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
import re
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
{source}
Write every deliverable into {out} and nothing else there.
This is an unattended probe run: do not publish or post anything, do not ask questions,
and finish with the deliverable on disk."""


def load(run):
    return json.loads((Path(run) / "run.json").read_text(encoding="utf-8"))


def save(run, data):
    (Path(run) / "run.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def fill(argv, **values):
    """Replace only the known placeholders, so JSON braces in a scorer prompt survive."""
    for key, value in values.items():
        argv = [arg.replace("{" + key + "}", value) for arg in argv]
    return argv


def skills_of(data):
    return Path(data["skills"])


def ledger(data):
    """The pack's own ledger is public; any other skills folder keeps its lessons beside it."""
    skills = skills_of(data)
    return LESSONS if skills == SKILLS else skills / "REFINE-LESSONS.md"


def labels(data):
    return ["base"] + [f"cand-{i}" for i in range(1, data["k"] + 1)]


def cmd_init(args):
    run = Path(args.run).resolve()
    if run.is_relative_to(PACK) and subprocess.run(["git", "check-ignore", "-q", str(run)], cwd=PACK).returncode:
        sys.exit("refuse: the run directory holds media; put it in the projects directory "
                 "or a gitignored folder such as outputs/")
    if (run / "run.json").exists():
        sys.exit(f"refuse: {run} already holds a run")
    skills = Path(args.skills).resolve() if args.skills else SKILLS
    if "synced" in skills.parts:
        sys.exit("refuse: a synced skills folder is overwritten from claude.ai; copy it to a "
                 "working folder and point --skills there")
    if not skills.is_dir():
        sys.exit(f"no skills folder at {skills}")
    task = json.loads(Path(args.task).read_text(encoding="utf-8"))
    for key in ("id", "request"):
        if not task.get(key):
            sys.exit(f"task file needs `{key}`")
    data = {"task": task, "k": args.k, "skills": str(skills), "probes": {}, "adopted": None}
    for label in labels(data):
        shutil.copytree(skills, run / label / "skills", symlinks=True)
        if label != "base":
            (run / label / "NOTES.md").write_text(
                "# Edits in this candidate\n\nFor each edit: the file, the change, and the moment "
                "in a deliverable, QA report, score or reviewer note that motivated it.\n", encoding="utf-8")
    save(run, data)
    print(f"Edit the skills under {run}/cand-*/skills/, record why in each NOTES.md, then probe.")


def workspace(data, run, label, name="ws"):
    """A folder whose .claude/skills is this harness. For the pack's own skills the rest of the
    pack (tools, scripts, CLAUDE.md) is linked in, because those skills call into it."""
    ws = run / label / name
    if ws.exists():
        shutil.rmtree(ws)
    shutil.copytree(run / label / "skills", ws / ".claude" / "skills", symlinks=True)
    if skills_of(data) == SKILLS:
        for entry in PACK.iterdir():
            if entry.name not in (".claude", ".git"):
                (ws / entry.name).symlink_to(entry)
    return ws


def score_of(stdout):
    """The last {"score": ...} object in a scorer's reply, unwrapping `claude -p` JSON output."""
    text = stdout
    try:
        wrapped = json.loads(stdout)
        if isinstance(wrapped, dict) and isinstance(wrapped.get("result"), str):
            text = wrapped["result"]
    except ValueError:
        pass
    for match in reversed(re.findall(r"\{[^{}]*\"score\"[^{}]*\}", text)):
        try:
            return json.loads(match)
        except ValueError:
            continue
    return {}


def probe_one(run, data, label):
    task = data["task"]
    ws = workspace(data, run, label)
    out = run / label / "out"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir()
    values = {"source": task.get("source", ""), "out": str(out), "ws": str(ws)}
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    started = time.monotonic()
    with (run / label / "trajectory.jsonl").open("w") as stdout, (run / label / "stderr.log").open("w") as stderr:
        result = subprocess.run(fill(task.get("executor", EXECUTOR), **values), cwd=ws, env=env,
                                input=PROMPT.format(request=task["request"], out=out,
                                                    source=f"\nSource: {values['source']}\n" if values["source"] else ""),
                                stdout=stdout, stderr=stderr, text=True,
                                timeout=task.get("timeout_s", 3600))
    record = {"rc": result.returncode, "wall_s": round(time.monotonic() - started, 1),
              "cost_usd": trajectory_cost(run / label / "trajectory.jsonl"), "renders": []}
    for video in sorted(out.glob(task.get("deliverable_glob", "*.mp4"))):
        if "score" in task:
            # Scored from the BASE skills, so a candidate cannot win by editing its own judge.
            reply = subprocess.run(fill(task["score"], file=str(video)), cwd=run / "base" / "scorer", env=env,
                                   capture_output=True, text=True, timeout=task.get("timeout_s", 3600))
            score = score_of(reply.stdout)
            record["renders"].append({"file": video.name, "qa_rc": reply.returncode,
                                      "score": score.get("score"),
                                      "verdict": str(score.get("verdict", "NO_SCORE")), "issues": {}})
            continue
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
    if "score" in data["task"]:
        workspace(data, run, "base", "scorer")
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for label, record in pool.map(lambda l: probe_one(run, data, l), todo):
            data["probes"][label] = record
            save(run, data)
            verdicts = ", ".join(shown(r) for r in record["renders"]) or "no deliverable"
            print(f"{label}: rc={record['rc']} {record['wall_s']}s ${record['cost_usd']:.2f} -> {verdicts}")


def shown(render):
    return render["verdict"] if render.get("score") is None else f"{render['score']}/100 {render['verdict']}"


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
    print("Blind ids. Read or watch each deliverable before you read the numbers; do not open key.json.\n")
    for anon, label in key.items():
        record = data["probes"][label]
        print(f"{anon}: rc={record['rc']} {record['wall_s']}s ${record['cost_usd']:.2f}")
        path = run / "compare" / anon
        if path.is_symlink():
            path.unlink()
        path.symlink_to(run / label / "out")  # the printed path must not name the label
        for render in record["renders"]:
            issues = " ".join(f"{k}={v}" for k, v in render["issues"].items() if v) or "none"
            print(f"   {path / render['file']}  {shown(render)}  issues: {issues}")
        if not record["renders"]:
            print("   no deliverable")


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
        # The ceiling stops git from finding an enclosing repo, which would re-root the paths.
        applied = subprocess.run(["git", "apply", "-p3", str(patch)], cwd=skills_of(data),
                                 env=dict(os.environ, GIT_CEILING_DIRECTORIES=str(skills_of(data).parent)),
                                 capture_output=True, text=True)
        if applied.returncode:
            sys.exit(f"the picks did not apply cleanly; nothing changed or recorded.\n{applied.stderr}")
    data["adopted"] = {"picks": picks, **lesson}
    save(run, data)
    entry = (f"\n## {date.today().isoformat()} · {data['task']['id']} · adopted {', '.join(picks)}\n"
             f"- cue: {lesson['cue']}\n- lesson: {lesson['lesson']}\n- evidence: {lesson['evidence']}\n")
    with ledger(data).open("a", encoding="utf-8") as stream:
        stream.write(entry)
    print(f"Adopted {', '.join(picks)} into {skills_of(data)}. Lesson appended to {ledger(data)}.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("init")
    p.add_argument("run")
    p.add_argument("--task", required=True)
    p.add_argument("--k", type=int, default=2)
    p.add_argument("--skills", help="skills folder to refine (default: this pack's .claude/skills)")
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
