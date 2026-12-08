#!/usr/bin/env python3
"""Say whether restarting this machine's T3 now is safe; exit 0 only when it is.

Used as ExecCondition= of t3code-carry-swap.service (drop-in
docs/fork/systemd/t3code-carry-swap.service.d/t3-quiet-guard.conf), so the night swap skips
(does not fail) while a T3 thread is open. carry_swap.sh's own quiet check does not see a T3 run
that waits on user input.

Not safe when T3's own database (read-only) shows any of:
  - a run with no completed_at (running, queued, waiting on input), except a held leftover (below)
  - a runtime request still pending (for example a user_input question)
  - an enabled scheduled task with next_run_at within the next SOON_MIN minutes (or overdue)
It looks twice, 20 seconds apart. Any error counts as not safe, including not being able to read
t3code.service's ActiveEnterTimestamp.

Held leftover (correction 2, 2026-12-07): a run that is queued with queueHeld true, never started
(startedAt null, every attempt still pending with no provider turn, no node started, no turn item
but its own user message) and requested before t3code.service's current ActiveEnterTimestamp is
not counted. T3 holds a message that arrives while the server stops; it starts only when the user
sends another message from an app or resumes the queue, and T3's restart recovery leaves a held
queued run as it is (ProviderRuntimeRecoveryService, `queueHeld === true && retryableRuns.length
=== 0`), so a restart neither runs it nor loses it. A queued run requested after the current start,
or one not held, still counts.

Exit 0 = safe, 1 = not safe or error. Prints one line (the journal keeps it) and appends it to
~/.local/state/t3code-fork/swap.log. Reads no secret and prints none.
Usage: t3-swap-guard [--once]   (--once skips the second look, for a quick check by hand)
"""
import datetime
import pathlib
import sqlite3
import subprocess
import sys
import time

HOME = pathlib.Path.home()
DB = HOME / ".t3/userdata/statev2.sqlite"
LOG = HOME / ".local/state/t3code-fork/swap.log"
# T3 is back on the new build at most 73 s after carry_swap.sh starts (swap.log, 2026-11-24 to
# 12-07), after this guard's 20 s second look; 5 minutes also covers the script's own wait for T3.
SOON_MIN = 5
SECOND_LOOK_S = 20

# Open runs, with what marks a held, never-started, itemless queued run (see the docstring).
OPEN_RUNS = """
select r.status, coalesce(t.title, r.thread_id), r.requested_at,
  r.status = 'queued'
  and json_extract(r.payload_json, '$.queueHeld') = 1
  and json_type(r.payload_json, '$.startedAt') = 'null'
  and not exists (select 1 from orchestration_v2_projection_turn_items i where i.run_id = r.run_id
                  and (i.type != 'user_message' or i.provider_turn_id is not null))
  and not exists (select 1 from orchestration_v2_projection_run_attempts a where a.run_id = r.run_id
                  and (a.status != 'pending' or a.provider_turn_id is not null))
  and not exists (select 1 from orchestration_v2_projection_provider_turns p
                  join orchestration_v2_projection_run_attempts a on p.run_attempt_id = a.attempt_id
                  where a.run_id = r.run_id)
  and not exists (select 1 from orchestration_v2_projection_nodes n where n.run_id = r.run_id
                  and n.started_at is not null)
from orchestration_v2_projection_runs r
left join orchestration_v2_projection_threads t using(thread_id)
where r.completed_at is null"""


def service_start():
    """t3code.service's current ActiveEnterTimestamp (UTC); raises when it cannot be read."""
    out = subprocess.run(
        ["systemctl", "--user", "show", "t3code.service", "-p", "ActiveEnterTimestamp",
         "--timestamp=us+utc", "--value"],
        capture_output=True, text=True, timeout=15, check=True).stdout.strip()
    return datetime.datetime.strptime(out, "%a %Y-%m-%d %H:%M:%S.%f UTC").replace(
        tzinfo=datetime.timezone.utc)


def reasons():
    """(why a restart is not safe now, held leftovers not counted); why is empty when safe."""
    if not DB.is_file():
        return [f"no T3 database at {DB}"], []
    started = service_start()
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10)
    try:
        now = datetime.datetime.now(datetime.timezone.utc)
        soon = (now + datetime.timedelta(minutes=SOON_MIN)).strftime("%Y-%m-%dT%H:%M:%S")
        why, ignored = [], []
        for status, title, requested, held in db.execute(OPEN_RUNS).fetchall():
            if held and datetime.datetime.fromisoformat(requested) < started:
                ignored.append(f"{status} in {title} (requested {requested})")
            else:
                why.append(f"{status} in {title}")
        if why:
            why = [f"{len(why)} open run(s): " + "; ".join(why)]
        n = db.execute("select count(*) from orchestration_v2_projection_runtime_requests "
                       "where status='pending'").fetchone()[0]
        if n:
            why.append(f"{n} runtime request(s) waiting")
        due = db.execute(
            "select title, next_run_at from scheduled_tasks where enabled=1 "
            "and next_run_at is not null and next_run_at < ?", (soon,)).fetchall()
        if due:
            why.append(f"scheduled task due within {SOON_MIN} min: "
                       + "; ".join(f"{t} at {d}" for t, d in due))
        return why, ignored
    finally:
        db.close()


def check():
    try:
        return reasons()
    except Exception as exc:  # any error: not safe
        return [f"guard error ({type(exc).__name__}: {exc})"], []


def say(msg):
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} [t3-swap-guard] {msg}"
    print(line, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def main(argv):
    why, ignored = check()
    if not why and "--once" not in argv:
        time.sleep(SECOND_LOOK_S)
        why, ignored = check()
    note = (f" | not counted, held from before T3's current start: {'; '.join(ignored)}"
            if ignored else "")
    if why:
        say("not safe to restart T3: " + " | ".join(why) + note)
        return 1
    say("safe: no open T3 run, no waiting request, no scheduled task due within "
        f"{SOON_MIN} min" + note)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
