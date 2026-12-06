#!/usr/bin/env python3
"""Rebase a copy of `carry` onto the newest upstream nightly, test it, and queue the carry.

Fetches upstream tags and origin. Refuses when `carry` does not hold the nightly the running
T3 build is on. Prints a lag line (how far `carry` is behind the newest nightly, and whether
the fork's `carry` matches the local one) and writes it to `<state>/lag.txt` on every run.
When a nightly newer than carry's base exists and no carry card is open in the taskboard
queue, rebases a detached copy of carry in a throwaway worktree, runs step 3 of
docs/fork/CARRY.md under `nice -n 15` when the rebase is clean, records `git range-diff`,
and files a queued work card that carries `carry` onto the nightly (rebase, conflicts,
checks) through the `assistant:t3code-carry` agent. With a carry card already open,
a newer nightly is noted on that card as its new target instead of filing a second one.
The check itself never moves `carry`, pushes, builds or swaps T3. Once `carry` holds the
nightly, carry_auto.sh builds it and carry_swap.sh swaps it in and pushes it to the fork.
The daily timer runs carry_auto.sh, which files its failures through `queue_carry` here.
"""

import argparse
import datetime
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
from pathlib import Path

NIGHTLY = "v*-nightly.*"
# Step 3 of docs/fork/CARRY.md on `carry`; change the two together.
STEP3 = [
    "corepack pnpm@12.14.0 install --frozen-lockfile",
    "vp test run --maxWorkers=2 apps/server/src/persistence/Migrations.test.ts"
    " apps/server/src/scheduledTasks apps/server/src/orchestration-v2/ThreadLaunchService.test.ts"
    " apps/server/src/orchestration-v2/ClaudeAutomaticDelivery.integration.test.ts"
    " apps/server/src/mcp/OrchestratorMcpService.test.ts"
    " apps/server/src/mcp/OrchestratorMcpService.activity.test.ts"
    " packages/contracts/src/scheduledTask.test.ts",
    "vp run --filter t3 --filter @t3tools/contracts --filter @t3tools/web"
    " --concurrency-limit 2 typecheck",
]
TAIL = 60
STEP_TIMEOUT = 45 * 60  # seconds per STEP3 command; t3code-carry-check.service's limit covers all


def git(repo, *args, check=True):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                       env={**os.environ, "GIT_EDITOR": "true"})
    if not check:
        return r
    if r.returncode:
        raise SystemExit(f"git {shlex.join(args)} failed in {repo}:\n{r.stderr.strip()}")
    return r.stdout.strip()


TITLE = "t3code carry onto"


def open_card(queue):
    """The carry card still open (not done) in QUEUE, as (path, text), else (None, "").
    Only a card's frontmatter `status:` and first `# ` heading count, not its body."""
    for p in sorted(queue.glob("*.md")):
        text = p.read_text(encoding="utf-8", errors="replace")
        m = re.match(r"---\n(.*?)\n---\n", text, re.S)
        front, body = (m[1], text[m.end():]) if m else ("", text)
        title = re.search(r"^# (.*)", body, re.M)
        if title and title[1].startswith(f"{TITLE} ") and \
                not re.search(r"^status:\s*done\s*$", front, re.M):
            return p, text
    return None, ""


def carry_checkout(repo):
    """The worktree of REPO that has `carry` checked out (the timers' one), else REPO."""
    path = repo
    for line in git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = Path(line.removeprefix("worktree "))
        elif line == "branch refs/heads/carry":
            return path
    return repo


def target(tag):
    """The card line naming the nightly to carry onto; a newer nightly's note repeats it."""
    return f"Target: `{tag}`"


def tag_date(tag):
    """The build date in a `v0.1.10-nightly.20261112.4580` tag, else None."""
    m = re.search(r"-nightly\.(\d{8})\.", tag)
    try:
        return datetime.datetime.strptime(m[1], "%Y%m%d").date() if m else None
    except ValueError:
        return None


def rebase(wt, tag):
    """Rebase WT's detached HEAD onto TAG, taking rerere's resolutions; the conflicted
    files on failure (the rebase is aborted), [] on success."""
    r = git(wt, "rebase", tag, check=False)
    while r.returncode:
        unmerged = git(wt, "diff", "--name-only", "--diff-filter=U").splitlines()
        # a rename/rename or rename/delete conflict leaves an unmerged path with no file
        markers = [f for f in unmerged if not (wt / f).is_file()
                   or re.search(r"^<{7} ", (wt / f).read_text(errors="replace"), re.M)]
        if not unmerged or markers or git(wt, "rerere", "remaining"):
            git(wt, "rebase", "--abort", check=False)
            return unmerged or ["(the rebase stopped with no conflicted file)"]
        git(wt, "add", "--", *unmerged)
        r = git(wt, "rebase", "--continue", check=False)
    return []


def run_bounded(script, cwd, out):
    """SCRIPT's exit code, or None when it ran past STEP_TIMEOUT and was killed with its
    whole process group (pnpm and the test workers it started)."""
    p = subprocess.Popen(["bash", "-c", script], cwd=cwd, stdout=out, stderr=subprocess.STDOUT,
                         start_new_session=True)
    try:
        return p.wait(timeout=STEP_TIMEOUT)
    except BaseException as e:
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        if not isinstance(e, subprocess.TimeoutExpired):
            raise
        return None


def step3(wt, tag, env_sh, logs):
    """Each failing check as (command, log tail)."""
    failures = []
    # env.sh puts the sro checkout's node_modules/.bin on PATH; the worktree's own must win
    prefix = (f". {shlex.quote(env_sh)} && " if env_sh else "") + \
        'export PATH="$PWD/node_modules/.bin:$PATH" && nice -n 15 '
    for i, cmd in enumerate(STEP3):
        log = logs / f"step3-{i}.log"
        with log.open("w") as out:
            code = run_bounded(prefix + cmd, wt, out)
        if code is None:
            cmd = f"{cmd} (timed out after {STEP_TIMEOUT} s)"
        if code != 0:
            tail = log.read_text(errors="replace").splitlines()[-TAIL:]
            failures.append((cmd, "\n".join(tail)))
    persistence = git(wt, "diff", "--stat", tag, "HEAD", "--", "apps/server/src/persistence")
    if persistence:
        failures.append(("git diff <tag> HEAD -- apps/server/src/persistence (must be empty)",
                         persistence))
    return failures


def fence(text):
    return f"```\n{text}\n```"


def installed_base(service_state, tags):
    """The nightly tag the running T3 build is on: `0.1.10-nightly.X.Y.scheduler.1` is on
    `v0.1.10-nightly.X.Y`."""
    try:
        version = json.loads(service_state.read_text())["activeVersion"]
    except (OSError, ValueError, KeyError) as e:
        raise SystemExit(f"cannot read the running T3 version from {service_state}: {e!r}")
    for tag in tags:
        if version == tag[1:] or version.startswith(tag[1:] + "."):
            return version, tag
    raise SystemExit(f"T3 runs {version}, which is on no {NIGHTLY} tag: cannot tell its carry")


def origin_warning(repo, carry):
    """A line for the log and the card when the fork's `carry` is not this one, else ''."""
    origin = git(repo, "rev-parse", "-q", "--verify", "refs/remotes/origin/carry", check=False)
    if origin.returncode:
        return f"warning: no `origin/carry` in {repo}: the fork has no `carry`."
    if origin.stdout.strip() != carry:
        return (f"warning: `origin/carry` ({origin.stdout.strip()[:10]}) is not `carry` "
                f"({carry[:10]}) in {repo}.")
    return ""


def lag_line(repo, carry, base, tag, warning):
    """How far `carry` is behind TAG, in the nightlies' days and upstream commits, and
    whether the fork's `carry` matches."""
    fork = warning.removeprefix("warning: ") if warning else \
        "The fork's `carry` matches the local one."
    if base == tag:
        return f"lag: `carry` ({carry[:10]}) is on the newest nightly `{tag}`. {fork}"
    commits = git(repo, "rev-list", "--count", f"{carry}..{tag}")
    old, new = tag_date(base), tag_date(tag)
    days = f"{(new - old).days} days and " if old and new else ""
    return (f"lag: `carry` ({carry[:10]}) is on `{base}`, {days}{commits} upstream commits "
            f"behind the newest nightly `{tag}`. {fork}")


# What the card's run does; docs/fork/CARRY.md and the agent hold the steps themselves.
WORK = """\
## What to do

Hand this card to the `assistant:t3code-carry` agent, for `docs/fork/CARRY.md` steps 1 to 3
on `carry` only, in the checkout `{checkout}` on `{host}`, which has `carry` checked out.
That checkout on `{host}` is the only one to change. Another machine may have a clone at the
same path, with its own older `carry` and its own T3: that one is not this, so tell the agent
plainly that every git, test and build command runs on `{host}` as `ssh {host} '...'`, unless
the run is on `{host}` itself. A machine without the agent follows its steps by hand the same
way. Steps 1 to 3: rebase `carry` onto the target nightly (the newest one when it runs; a
newer target may be noted under Progress), resolve every conflict, and run the checks. Have it
stop there, with no swap.

Close the card with the agent's report when `carry` on `{host}` holds the target and the
checks pass. Then start the build the same day:
`ssh {host} systemctl --user start --no-block t3code-carry-check.service` (drop the
`ssh {host}` on `{host}` itself). That runs `carry_auto.sh`, which builds the new `carry` once
this card is closed, and `carry_swap.sh` installs it in that night's quiet hours and pushes
`carry` to the fork. If the run cannot start it, the hourly `carry_auto.sh` runs (06:30 to
23:30) build it within the hour.

When the agent stops instead (a conflict it cannot resolve with the fix kept, a failing
check), park the card for the owner with that report; nothing else here needs them.

Never push to `upstream`, and never push to the fork from this card's run.
"""

# The machine whose watcher works a carry card: it has the agent and reaches this host over ssh.
CARD_MACHINE = "ubuntu-hub"


def work(checkout):
    return WORK.format(checkout=checkout, host=socket.gethostname())


def card(tag, base, carry, conflicts, failures, range_diff, logs, checkout, lag, warning=""):
    """A queued work card that carries `carry` onto TAG, starting from the trial's result."""
    head = (f"{target(tag)}\n\n{lag}\n\nThe carry check rebased a detached copy of `carry` "
            f"({carry[:10]}, on `{base}`) onto `{tag}` in a throwaway worktree; `carry` itself "
            f"did not move. Logs: {logs}")
    if warning:
        head += f"\n\n{warning}"
    work_text = work(checkout)
    if conflicts:
        files = "\n".join(f"- `{f}`" for f in conflicts)
        return (f"{TITLE} {tag}: resolve the rebase conflicts\n{head}\n\n"
                f"The trial rebase stopped on these files (rerere had no resolution):\n"
                f"{files}\n\n{work_text}")
    rd = f"`git range-diff {base}..carry {tag}..<rebased>`:\n{fence(range_diff)}"
    if failures:
        parts = "\n\n".join(f"`{cmd}` failed:\n{fence(tail)}" for cmd, tail in failures)
        return (f"{TITLE} {tag}: rebase it; the trial checks failed\n{head}\n\n{rd}"
                f"\n\nCARRY.md step 3 on the trial rebase:\n\n{parts}\n\n{work_text}")
    return (f"{TITLE} {tag}: apply the clean rebase\n{head}\n\n{rd}\n\n"
            f"CARRY.md step 3 passed on the trial rebase.\n\n{work_text}")


def taskboard(cmd, *args, stdin):
    r = subprocess.run([*shlex.split(cmd), "taskboard.py", *args], input=stdin,
                       capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"taskboard.py {args[0]} failed:\n{r.stderr.strip()}")
    return r.stdout.strip()


def note_open(tb, queue, tag, lag):
    """The open carry card, after noting TAG on it as the new target when it names another;
    None when no carry card is open."""
    held, text = open_card(queue)
    if not held:
        return None
    if target(tag) in text:
        print(f"the open carry card {held} already targets {tag}")
    else:
        taskboard(tb, "note", str(held), "--stdin",
                  stdin=f"{target(tag)}, a newer nightly: carry onto it instead.\n{lag}")
        print(f"{tag} noted on the open carry card {held}")
    return held


def file_card(tb, queue, body, machine=CARD_MACHINE):
    """File BODY as a queued card for MACHINE's watcher, never lent elsewhere. When MACHINE is
    empty, or taskboard refuses it (it stopped reporting to the fleet), file it for any machine
    and say why in the card."""
    add = ["add", "--dir", str(queue), "--priority", "medium"]
    if machine:
        try:
            path = taskboard(tb, *add, "--machine", machine, "--offload", "never", "--stdin",
                             stdin=body).removeprefix("queued: ")
            print(f"filed {path} (queued for {machine})")
            return
        except SystemExit as e:
            body += (f"\n\nNot sent to `{machine}`, the machine with the agent: taskboard "
                     f"refused it, so any machine's watcher may take this card.\n{fence(str(e))}")
    else:
        body += ("\n\nNot sent to a machine: `CARRY_CARD_MACHINE` is empty, so any machine's "
                 "watcher may take this card.")
    path = taskboard(tb, *add, "--stdin", stdin=body).removeprefix("queued: ")
    print(f"filed {path} (queued)")


def queue_carry(tb, checkout, tag, lag, what, details, machine=CARD_MACHINE):
    """carry_auto.sh's failure: note TAG on the open carry card, or file a queued one for
    MACHINE that sends the agent to CHECKOUT, the worktree with `carry` checked out."""
    queue = default_queue(tb)
    if not note_open(tb, queue, tag, lag):
        file_card(tb, queue, f"{TITLE} {tag}: {what}\n{target(tag)}\n\n{lag}\n\n{details}"
                             f"\n\n{work(checkout)}", machine)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", type=Path, default=Path.home() / "repos/personal/t3code")
    ap.add_argument("--work-root", type=Path, default=Path.home() / "scratch/carry-check")
    ap.add_argument("--state", type=Path,
                    default=Path.home() / ".local/state/t3code-fork/carry-check")
    ap.add_argument("--service-state", type=Path,
                    default=Path.home() / ".t3/runtime/service-state.json",
                    help="names the running T3 version, whose nightly carry must hold")
    ap.add_argument("--queue", type=Path, help="the taskboard queue dir (default: taskboard's)")
    ap.add_argument("--env-sh", default=str(Path.home() / "scratch/tools/env.sh"),
                    help="sourced before step 3; empty to skip")
    ap.add_argument("--card-machine", default=os.environ.get("CARRY_CARD_MACHINE", CARD_MACHINE),
                    help="the machine whose watcher works the card; empty for any")
    ap.add_argument("--taskboard", default="zplug taskboard",
                    help="command that runs taskboard's scripts (tests pass a stub)")
    a = ap.parse_args(argv)
    try:
        return check(a)
    except SystemExit as e:
        print(e, file=sys.stderr)
        return 1


def default_queue(taskboard):
    r = subprocess.run([*shlex.split(taskboard), "zconfig.py", "load", "taskboard"],
                       capture_output=True, text=True)
    cfg = json.loads(r.stdout) if r.returncode == 0 else {}
    if not cfg.get("vaultRoot") or not cfg.get("tasksSubdir"):
        raise SystemExit("taskboard config has no vaultRoot/tasksSubdir: pass --queue")
    return Path(cfg["vaultRoot"]) / cfg["tasksSubdir"]


def check(a):
    a.state.mkdir(parents=True, exist_ok=True)
    with open(a.state / ".lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another carry check is already running")
            return 0
        return locked_check(a)


def locked_check(a):
    a.queue = a.queue or default_queue(a.taskboard)
    # a run killed past its unit's timeout leaves its worktree behind
    for line in git(a.repo, "worktree", "list", "--porcelain").splitlines():
        path = Path(line.removeprefix("worktree "))
        if line.startswith("worktree ") and path.parent.resolve() == a.work_root.resolve():
            git(a.repo, "worktree", "remove", "--force", str(path), check=False)
    git(a.repo, "fetch", "--quiet", "--tags", "upstream")
    git(a.repo, "fetch", "--quiet", "--prune", "origin")
    tags = git(a.repo, "tag", "-l", NIGHTLY, "--sort=-v:refname").splitlines()
    if not tags:
        raise SystemExit(f"no {NIGHTLY} tag in {a.repo}")
    r = git(a.repo, "rev-parse", "-q", "--verify", "refs/heads/carry", check=False)
    if r.returncode:
        raise SystemExit(f"no `carry` branch in {a.repo}")
    tag, carry = tags[0], r.stdout.strip()
    base = git(a.repo, "describe", "--tags", "--abbrev=0", "--match", NIGHTLY, carry)
    version, running = installed_base(a.service_state, tags)
    if git(a.repo, "merge-base", "--is-ancestor", running, carry, check=False).returncode:
        raise SystemExit(f"`carry` ({carry[:10]}) in {a.repo} is on {base}, but T3 runs "
                         f"{version}, on {running}: this carry is stale, not the one installed")
    warning = origin_warning(a.repo, carry)
    current = git(a.repo, "merge-base", "--is-ancestor", tag, carry, check=False).returncode == 0
    lag = lag_line(a.repo, carry, tag if current else base, tag, warning)
    print(lag)
    (a.state / "lag.txt").write_text(lag + "\n")
    if current:
        print(f"carry is already on {tag}: nothing to check")
        return 0
    if note_open(a.taskboard, a.queue, tag, lag):
        return 0

    logs, wt = a.state / tag, a.work_root / tag
    logs.mkdir(parents=True, exist_ok=True)
    if wt.exists():
        git(a.repo, "worktree", "remove", "--force", str(wt), check=False)
        shutil.rmtree(wt, ignore_errors=True)
    git(a.repo, "worktree", "prune")
    git(a.repo, "worktree", "add", "--quiet", "--detach", str(wt), carry)
    try:
        conflicts = rebase(wt, tag)
        range_diff = failures = None
        if not conflicts:
            range_diff = git(wt, "range-diff", f"{base}..{carry}", f"{tag}..HEAD")
            (logs / "range-diff.txt").write_text(range_diff + "\n")
            failures = step3(wt, tag, a.env_sh, logs)
    finally:
        git(a.repo, "worktree", "remove", "--force", str(wt), check=False)
        git(a.repo, "worktree", "prune")

    body = card(tag, base, carry, conflicts, failures, range_diff, logs,
                carry_checkout(a.repo), lag, warning)
    (logs / "card.md").write_text(body + "\n")
    file_card(a.taskboard, a.queue, body, a.card_machine)
    return 0


if __name__ == "__main__":
    # systemd stops a run past TimeoutStartSec with SIGTERM: unwind so the worktree goes
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("stopped by SIGTERM"))
    sys.exit(main())
