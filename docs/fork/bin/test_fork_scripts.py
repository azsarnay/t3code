"""Tests for fork_sync.py and carry_check.py against throwaway git repos.

Run: python3 -m unittest discover -s docs/fork/bin
"""

import contextlib
import fcntl
import io
import json
import os
import re
import select
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# keep the machine's global hooks (commit-msg, pre-push) out of the fixtures
os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import carry_check  # noqa: E402
import fork_sync  # noqa: E402

TASKBOARD_STUB = """\
import json
import sys
from pathlib import Path
args = sys.argv[1:]
assert args[0] == "taskboard.py", args
if args[1] == "add":
    queue = Path(args[args.index("--dir") + 1])
    front = "status: queued\\n"
    if "--machine" in args:   # like taskboard: the machine must report in the queue's _fleet
        machine = args[args.index("--machine") + 1]
        if not (queue / "_fleet" / f"{machine}.json").is_file():
            sys.exit(f"no machine {machine!r} reports in {queue / '_fleet'}")
        front += f"machine: {machine}\\n"
    if "--offload" in args:
        front += f"offload: {args[args.index('--offload') + 1]}\\n"
    title, _, body = sys.stdin.read().partition("\\n")
    n = len(list(queue.glob("*.md"))) + len(list((queue / "Archive").glob("*.md"))) + 1
    card = queue / f"card-{n}.md"
    card.write_text(f"---\\n{front}---\\n\\n# {title}\\n\\n## Task\\n{body}\\n")
    print(f"queued: {card}")
    sys.exit()
card = Path(args[2])
assert args[1:] == ["note", str(card), "--stdin"], args
card.write_text(card.read_text() + f"\\n## Progress\\n- {sys.stdin.read()}\\n")
"""

GH_STUB = """\
import sys
from pathlib import Path
Path(sys.argv[1]).open("a").write(" ".join(sys.argv[2:]) + "\\n")
"""


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def commit(repo, name, text, message):
    (Path(repo) / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def refs(repo):
    return git(repo, "for-each-ref", "--format=%(refname) %(objectname)")


def init(path):
    git(path.parent, "init", "-q", "-b", "main", str(path))
    git(path, "config", "user.email", "you@example.com")
    git(path, "config", "user.name", "you")
    return path


def assert_work_card(test, card, checkout, tag="v0.1.0-nightly.2"):
    """Queued with no question, so the watcher works it. The body hands the rebase to the
    agent, in CHECKOUT (where `carry` is checked out), and leaves the build, the swap and the
    push to the fork to the timers."""
    text = card.read_text()
    host = socket.gethostname()
    test.assertIn(f"in the checkout `{checkout}` on `{host}`, which has `carry` checked out", text)
    test.assertIn(f"`ssh {host} systemctl --user start --no-block t3code-carry-check.service`",
                  text)
    test.assertIn(f"every git, test and build command runs on `{host}` as `ssh {host} '...'`",
                  " ".join(text.split()))
    test.assertIn("status: queued", text)
    test.assertNotIn("## Needs from you", text)
    test.assertNotIn("Close it", text)
    test.assertIn(f"Target: `{tag}`", text)
    test.assertIn("`assistant:t3code-carry`", text)
    test.assertIn("`carry_auto.sh`", text)
    test.assertIn("Never push to `upstream`", text)


class Fixture:
    """An upstream with two nightly tags, a fork clone whose `carry` sits on the first and
    matches `origin/carry`, and T3 running a build on the first."""

    def __init__(self, root, conflict=False):
        """conflict: False, True (both edit app.txt) or "rename" (both rename it)."""
        self.root = Path(root)
        work = init(self.root / "upstream-work")
        commit(work, "app.txt", "one\n", "base")
        git(work, "tag", "v0.1.0-nightly.1")
        self.base = "v0.1.0-nightly.1"
        if conflict == "rename":
            git(work, "mv", "app.txt", "up-app.txt")
            git(work, "commit", "-qm", "upstream rename")
        else:
            commit(work, "app.txt" if conflict else "up.txt", "two\n", "upstream change")
        commit(work, "other.txt", "x\n", "upstream other")
        git(work, "tag", "v0.1.0-nightly.2")
        self.upstream = self.root / "upstream.git"
        git(self.root, "clone", "-q", "--bare", str(work), str(self.upstream))

        self.repo = self.root / "sro"
        git(self.root, "clone", "-q", "-o", "upstream", str(self.upstream), str(self.repo))
        git(self.repo, "config", "user.email", "you@example.com")
        git(self.repo, "config", "user.name", "you")
        git(self.repo, "remote", "set-url", "--push", "upstream", "DISABLED-fork-only")
        git(self.repo, "switch", "-q", "-c", "carry", self.base)
        git(self.repo, "branch", "-q", "-D", "main")
        if conflict == "rename":
            git(self.repo, "mv", "app.txt", "our-app.txt")
            git(self.repo, "commit", "-qm", "fix")
        else:
            commit(self.repo, "app.txt" if conflict else "fix.txt", "ours\n", "fix")
        commit(self.repo, "carry.md", "notes\n", "notes")
        self.fork = self.root / "fork.git"
        git(self.root, "init", "-q", "--bare", str(self.fork))
        git(self.repo, "remote", "add", "origin", str(self.fork))
        git(self.repo, "push", "-q", "origin", "carry")
        git(self.repo, "fetch", "-q", "origin")
        self.service_state = self.root / "service-state.json"
        self.installed("0.1.0-nightly.1.scheduler.1")
        self.queue = self.root / "queue"
        (self.queue / "Archive").mkdir(parents=True)
        self.stub = self.root / "taskboard_stub.py"
        self.stub.write_text(TASKBOARD_STUB)

    def installed(self, version):
        self.service_state.write_text(json.dumps({"protocol": 3, "activeVersion": version}))

    def run(self, step3=("true",), env_sh=""):
        carry_check.STEP3 = list(step3)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = carry_check.main([
                "--repo", str(self.repo), "--work-root", str(self.root / "work"),
                "--state", str(self.root / "state"), "--queue", str(self.queue),
                "--service-state", str(self.service_state),
                "--env-sh", env_sh, "--taskboard", f"{sys.executable} {self.stub}"])
        return code, out.getvalue()

    def body(self):
        return (self.root / "state" / "v0.1.0-nightly.2" / "card.md").read_text()

    def nightly(self, tag):
        """Upstream publishes another nightly TAG on top of the newest one."""
        work = self.root / "upstream-work"
        commit(work, "later.txt", tag + "\n", f"upstream {tag}")
        git(work, "tag", tag)
        git(work, "push", "-q", str(self.upstream), "HEAD:refs/heads/main", tag)

    def cards(self):
        return sorted(self.queue.glob("*.md")) + sorted((self.queue / "Archive").glob("*.md"))


class CarryCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, carry_check, "STEP3", carry_check.STEP3)
        self.addCleanup(setattr, carry_check, "STEP_TIMEOUT", carry_check.STEP_TIMEOUT)

    def assert_untouched(self, f, carry_before, upstream_before):
        self.assertEqual(git(f.repo, "rev-parse", "carry"), carry_before)
        self.assertEqual(git(f.repo, "branch", "--show-current"), "carry")
        self.assertEqual(refs(f.upstream), upstream_before)
        self.assertEqual(git(f.repo, "worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertEqual(git(f.repo, "branch", "--format=%(refname:short)"), "carry")

    def assert_work_card(self, f, card, tag="v0.1.0-nightly.2"):
        assert_work_card(self, card, os.path.realpath(f.repo), tag)

    def test_clean_rebase_queues_one_card_that_applies_it(self):
        f = Fixture(self.tmp.name)
        carry, upstream = git(f.repo, "rev-parse", "carry"), refs(f.upstream)
        code, _ = f.run()
        self.assertEqual(code, 0)
        [card] = f.cards()
        text = card.read_text()
        self.assertIn("# t3code carry onto v0.1.0-nightly.2: apply the clean rebase\n", text)
        self.assertIn("range-diff", text)
        self.assertTrue((f.root / "state" / "v0.1.0-nightly.2" / "range-diff.txt").read_text())
        self.assert_work_card(f, card)
        self.assert_untouched(f, carry, upstream)

        code, out = f.run()
        self.assertEqual((code, f.cards()), (0, [card]))
        self.assertIn("already targets v0.1.0-nightly.2", out)
        self.assertNotIn("## Progress", card.read_text())

    def test_card_names_the_worktree_that_has_carry(self):
        f = Fixture(self.tmp.name)
        git(f.repo, "switch", "-q", "--detach")
        wt = Path(os.path.realpath(f.root)) / "carry-wt"
        git(f.repo, "worktree", "add", "-q", str(wt), "carry")
        code, out = f.run()
        self.assertEqual(code, 0, out)
        [card] = f.cards()
        assert_work_card(self, card, wt)
        self.assertNotIn(f"`{f.repo}`", card.read_text())

    def test_only_the_title_and_frontmatter_mark_an_open_carry_card(self):
        f = Fixture(self.tmp.name)
        (f.queue / "a-quotes.md").write_text(
            "---\nstatus: queued\n---\n\n# Look at this card\n\n"
            "# t3code carry onto v0.1.0-nightly.2: resolve the rebase conflicts\n")
        (f.queue / "b-open.md").write_text(
            "---\nstatus: started\n---\n\n# t3code carry onto v0.1.0-nightly.1: x\n\n"
            "status: done\n")
        self.assertEqual(carry_check.open_card(f.queue)[0], f.queue / "b-open.md")
        (f.queue / "b-open.md").write_text("---\nstatus: done\n---\n\n# t3code carry onto v1: x\n")
        self.assertEqual(carry_check.open_card(f.queue), (None, ""))

    def test_done_card_does_not_hold_the_next_one(self):
        f = Fixture(self.tmp.name)
        f.run()
        [card] = f.cards()
        card.write_text(card.read_text().replace("status: queued", "status: done"))
        f.run()
        self.assertEqual(len(f.cards()), 2)

    def test_open_card_takes_a_newer_nightly_as_its_target(self):
        f = Fixture(self.tmp.name, conflict=True)
        carry = git(f.repo, "rev-parse", "carry")
        f.run()
        [card] = f.cards()
        card.write_text(card.read_text().replace("status: queued", "status: needs-input"))
        f.nightly("v0.1.0-nightly.3")
        upstream = refs(f.upstream)
        code, out = f.run()
        self.assertEqual((code, f.cards()), (0, [card]))
        self.assertIn("v0.1.0-nightly.3 noted on the open carry card", out)
        text = card.read_text()
        self.assertIn("Target: `v0.1.0-nightly.3`, a newer nightly", text)
        self.assertIn("behind the newest nightly `v0.1.0-nightly.3`", text)
        self.assertIn("status: needs-input", text)
        f.run()
        self.assertEqual(card.read_text(), text)
        self.assertFalse((f.root / "state" / "v0.1.0-nightly.3").exists())
        self.assert_untouched(f, carry, upstream)

    def test_lag_line_names_tag_commits_days_and_the_fork(self):
        f = Fixture(self.tmp.name)
        _, out = f.run()
        line = ("lag: `carry` ({}) is on `v0.1.0-nightly.1`, 2 upstream commits behind the "
                "newest nightly `v0.1.0-nightly.2`. The fork's `carry` matches the local one.")
        line = line.format(git(f.repo, "rev-parse", "carry")[:10])
        self.assertIn(line, out)
        self.assertEqual((f.root / "state" / "lag.txt").read_text(), line + "\n")
        self.assertIn(line, f.cards()[0].read_text())

        git(f.repo, "tag", "v0.1.0-nightly.20261101.1", "v0.1.0-nightly.1")
        git(f.repo, "tag", "v0.1.0-nightly.20261123.2", "v0.1.0-nightly.2")
        carry = git(f.repo, "rev-parse", "carry")
        self.assertIn("is on `v0.1.0-nightly.20261101.1`, 22 days and 2 upstream commits behind",
                      carry_check.lag_line(f.repo, carry, "v0.1.0-nightly.20261101.1",
                                           "v0.1.0-nightly.20261123.2", ""))
        moved = carry_check.lag_line(f.repo, carry, "v0.1.0-nightly.1", "v0.1.0-nightly.2",
                                     "warning: `origin/carry` (abc) is not `carry` (def) in x.")
        self.assertTrue(moved.endswith(" `origin/carry` (abc) is not `carry` (def) in x."), moved)

    def test_lag_line_when_carry_is_current(self):
        f = Fixture(self.tmp.name)
        git(f.repo, "rebase", "-q", "v0.1.0-nightly.2")
        _, out = f.run()
        self.assertIn("is on the newest nightly `v0.1.0-nightly.2`", out)
        self.assertIn("newest nightly", (f.root / "state" / "lag.txt").read_text())

    def test_conflict_lists_files_and_leaves_carry(self):
        f = Fixture(self.tmp.name, conflict=True)
        carry, upstream = git(f.repo, "rev-parse", "carry"), refs(f.upstream)
        f.run(step3=("false",))
        [card] = f.cards()
        text = card.read_text()
        self.assertIn("# t3code carry onto v0.1.0-nightly.2: resolve the rebase conflicts\n",
                      text)
        self.assertIn("app.txt", text)
        self.assert_work_card(f, card)
        self.assert_untouched(f, carry, upstream)

    def test_conflict_on_a_path_with_no_file_lists_it(self):
        f = Fixture(self.tmp.name, conflict="rename")
        carry, upstream = git(f.repo, "rev-parse", "carry"), refs(f.upstream)
        code, _ = f.run()
        self.assertEqual(code, 0)
        [card] = f.cards()
        text = card.read_text()
        self.assertIn("resolve the rebase conflicts", text)
        self.assertIn("`app.txt`", text)
        self.assert_untouched(f, carry, upstream)

    def test_conflict_rerere_already_resolved_rebases(self):
        f = Fixture(self.tmp.name, conflict=True)
        git(f.repo, "config", "rerere.enabled", "true")
        git(f.repo, "switch", "-q", "-c", "teach", "carry")
        subprocess.run(["git", "-C", str(f.repo), "rebase", "-q", "v0.1.0-nightly.2"],
                       capture_output=True)
        (f.repo / "app.txt").write_text("resolved\n")
        git(f.repo, "add", "app.txt")
        subprocess.run(["git", "-C", str(f.repo), "rebase", "--continue"], check=True,
                       capture_output=True, env={**os.environ, "GIT_EDITOR": "true"})
        git(f.repo, "switch", "-q", "carry")
        git(f.repo, "branch", "-q", "-D", "teach")
        carry, upstream = git(f.repo, "rev-parse", "carry"), refs(f.upstream)
        f.run()
        [card] = f.cards()
        self.assertIn("apply the clean rebase", card.read_text())
        self.assert_untouched(f, carry, upstream)

    def test_failing_checks_name_the_failing_command(self):
        f = Fixture(self.tmp.name)
        carry, upstream = git(f.repo, "rev-parse", "carry"), refs(f.upstream)
        f.run(step3=("true", "echo boom-output; false"))
        [card] = f.cards()
        text = card.read_text()
        self.assertIn("# t3code carry onto v0.1.0-nightly.2: rebase it; the trial checks "
                      "failed", text)
        self.assertIn("echo boom-output; false", text)
        self.assertIn("boom-output", text)
        self.assert_work_card(f, card)
        self.assert_untouched(f, carry, upstream)

    def test_checks_run_under_nice_15(self):
        f = Fixture(self.tmp.name)
        f.run(step3=("sh -c 'echo niceness=$(nice); false'",))
        self.assertIn(f"niceness={min(os.nice(0) + 15, 19)}", f.cards()[0].read_text())

    def test_worktree_tools_win_over_env_sh(self):
        f = Fixture(self.tmp.name)
        old = f.root / "old-bin"
        old.mkdir()
        (old / "vp").write_text("#!/bin/sh\necho old-vp\nexit 1\n")
        (old / "vp").chmod(0o755)
        env_sh = f.root / "env.sh"
        env_sh.write_text(f'export PATH="{old}:$PATH"\n')
        install = ("mkdir -p node_modules/.bin && printf '#!/bin/sh\\necho worktree-vp\\nexit 1\\n'"
                   " > node_modules/.bin/vp && chmod +x node_modules/.bin/vp")
        f.run(step3=(install, "vp"), env_sh=str(env_sh))
        text = f.cards()[0].read_text()
        self.assertIn("worktree-vp", text)
        self.assertNotIn("old-vp", text)

    def test_hung_check_is_killed_with_its_children_and_cleaned_up(self):
        f = Fixture(self.tmp.name)
        carry, upstream = git(f.repo, "rev-parse", "carry"), refs(f.upstream)
        carry_check.STEP_TIMEOUT = 1
        pid_file = f.root / "sleep.pid"
        code, _ = f.run(step3=(f"sleep 600 & echo $! > {pid_file}; wait", "true"))
        self.assertEqual(code, 0)
        [card] = f.cards()
        self.assertRegex(card.read_text(), r"sleep 600 .*\(timed out after 1 s\)")
        try:
            fd = os.pidfd_open(int(pid_file.read_text()))
        except ProcessLookupError:
            pass
        else:
            with os.fdopen(fd) as pidfd:
                self.assertTrue(select.select([pidfd], [], [], 10)[0], "the check's child survived")
        self.assertFalse((f.root / "work" / "v0.1.0-nightly.2").exists())
        self.assert_untouched(f, carry, upstream)

    def test_worktree_left_by_a_killed_run_is_removed(self):
        f = Fixture(self.tmp.name)
        carry, upstream = git(f.repo, "rev-parse", "carry"), refs(f.upstream)
        stale = f.root / "work" / "v0.0.9-nightly.1"
        git(f.repo, "worktree", "add", "-q", "--detach", str(stale), "carry")
        f.run()
        self.assertEqual(len(f.cards()), 1)
        self.assertFalse(stale.exists())
        self.assert_untouched(f, carry, upstream)

    def test_overlapping_run_does_nothing(self):
        f = Fixture(self.tmp.name)
        carry, upstream = git(f.repo, "rev-parse", "carry"), refs(f.upstream)
        (f.root / "state").mkdir()
        with open(f.root / "state" / ".lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            code, out = f.run()
        self.assertEqual((code, f.cards()), (0, []))
        self.assertIn("already running", out)
        self.assert_untouched(f, carry, upstream)

    def test_carry_already_on_newest_nightly_files_nothing(self):
        f = Fixture(self.tmp.name)
        git(f.repo, "rebase", "-q", "v0.1.0-nightly.2")
        code, out = f.run()
        self.assertEqual((code, f.cards()), (0, []))
        self.assertIn("already on", out)

    def test_carry_older_than_the_running_build_is_refused(self):
        f = Fixture(self.tmp.name)
        carry, upstream = git(f.repo, "rev-parse", "carry"), refs(f.upstream)
        f.installed("0.1.0-nightly.2.scheduler.1")
        code, out = f.run()
        self.assertEqual((code, f.cards()), (1, []))
        self.assertIn("v0.1.0-nightly.2", out)
        self.assertIn("stale", out)
        self.assert_untouched(f, carry, upstream)

    def test_running_build_on_no_known_nightly_is_refused(self):
        for version in ("0.1.0-nightly.9.scheduler.1", "0.1.0-nightly.10", "0.2.0"):
            with self.subTest(version), tempfile.TemporaryDirectory() as tmp:
                f = Fixture(tmp)
                f.installed(version)
                code, out = f.run()
                self.assertEqual((code, f.cards()), (1, []))
                self.assertIn(version, out)

    def test_missing_service_state_is_refused(self):
        f = Fixture(self.tmp.name)
        f.service_state.unlink()
        code, out = f.run()
        self.assertEqual((code, f.cards()), (1, []))
        self.assertIn(str(f.service_state), out)

    def test_missing_carry_branch_is_refused(self):
        f = Fixture(self.tmp.name)
        git(f.repo, "switch", "-q", "--detach")
        git(f.repo, "branch", "-q", "-D", "carry")
        code, out = f.run()
        self.assertEqual((code, f.cards()), (1, []))
        self.assertIn(f"no `carry` branch in {f.repo}", out)

    def test_carry_diverged_from_origin_carry_warns_in_log_and_card(self):
        f = Fixture(self.tmp.name)
        old = git(f.repo, "rev-parse", "carry")
        git(f.repo, "commit", "-q", "--amend", "-m", "notes, rebased")
        code, out = f.run()
        self.assertEqual(code, 0)
        [card] = f.cards()
        warning = f"`origin/carry` ({old[:10]}) is not `carry`"
        self.assertIn(warning, out)
        self.assertIn(warning, card.read_text())
        self.assert_work_card(f, card)

    def test_origin_carry_moved_on_the_fork_warns(self):
        f = Fixture(self.tmp.name)
        clone = f.root / "elsewhere"
        git(f.root, "clone", "-q", "-b", "carry", str(f.fork), str(clone))
        git(clone, "config", "user.email", "you@example.com")
        git(clone, "config", "user.name", "you")
        moved = commit(clone, "more.txt", "x\n", "more")
        git(clone, "push", "-q", "origin", "carry")
        code, out = f.run()
        self.assertEqual(code, 0)
        self.assertIn(f"`origin/carry` ({moved[:10]}) is not `carry`", out)

    def test_missing_origin_carry_warns(self):
        f = Fixture(self.tmp.name)
        git(f.fork, "branch", "-q", "-D", "carry")
        code, out = f.run()
        self.assertEqual(code, 0)
        self.assertIn("no `origin/carry`", out)
        self.assertIn("no `origin/carry`", f.cards()[0].read_text())

    def test_matching_origin_carry_does_not_warn(self):
        f = Fixture(self.tmp.name)
        _, out = f.run()
        self.assertNotIn("origin/carry", out)
        self.assertNotIn("origin/carry", f.cards()[0].read_text())


ZPLUG_STUB = """\
#!/bin/sh
shift
[ "$1" = zconfig.py ] && { printf '{"vaultRoot": "%s", "tasksSubdir": "queue"}' "$FIXTURE_ROOT"; exit; }
exec python3 "$FIXTURE_ROOT/taskboard_stub.py" "$@"
"""

BUILD_STUB = """\
#!/bin/sh
[ -e "$HOME/build-fails" ] && { echo boom-build; exit 1; }
echo "built $*"
"""


class AutoFixture(Fixture):
    """Fixture laid out as carry_auto.sh expects under a throwaway HOME: the clone, a copy of
    this directory as the timers' checkout with carry_build.sh stubbed, the fork's `main`
    holding the nightlies, and `zplug` pointing taskboard at the fixture's queue."""

    def __init__(self, root, conflict=False):
        super().__init__(root, conflict)
        git(self.root / "upstream-work", "push", "-q", str(self.fork), "HEAD:refs/heads/main")
        self.home = self.root / "home"
        personal = self.home / "repos/personal"
        personal.mkdir(parents=True)
        (personal / "t3code").symlink_to(self.repo)
        scripts = self.root / "carry-wt/docs/fork/bin"
        scripts.mkdir(parents=True)
        for src in Path(__file__).resolve().parent.glob("*.[ps][yh]"):
            (scripts / src.name).write_text(src.read_text())
            (scripts / src.name).chmod(0o755)
        (scripts / "carry_build.sh").write_text(BUILD_STUB)
        self.carry_wt = personal / "t3code-carry"
        self.carry_wt.symlink_to(self.root / "carry-wt")
        self.script = scripts / "carry_auto.sh"
        (self.home / ".local/bin").mkdir(parents=True)
        (self.home / ".local/bin/zplug").write_text(ZPLUG_STUB)
        (self.home / ".local/bin/zplug").chmod(0o755)
        self.state = self.home / ".local/state/t3code-fork"

    def nightly(self, tag):
        super().nightly(tag)
        git(self.root / "upstream-work", "push", "-q", str(self.fork), "HEAD:refs/heads/main")

    def run(self, **env):
        r = subprocess.run([str(self.script)], capture_output=True, text=True,
                           env={**{k: v for k, v in os.environ.items()
                                   if k != "CARRY_CARD_MACHINE"},
                                "HOME": str(self.home), "FIXTURE_ROOT": str(self.root), **env})
        return r.returncode, r.stdout + r.stderr


class CarryAutoTest(unittest.TestCase):
    """carry_auto.sh, which the daily timer runs: a failure queues the carry for the agent."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_clean_rebase_builds_and_files_nothing(self):
        f = AutoFixture(self.tmp.name)
        code, out = f.run()
        self.assertEqual((code, f.cards()), (0, []), out)
        self.assertIn("TAG=v0.1.0-nightly.2", (f.state / "pending").read_text())
        self.assertIn("behind the newest nightly `v0.1.0-nightly.2`",
                      (f.state / "lag.txt").read_text())

    def test_conflict_queues_a_work_card_and_leaves_carry(self):
        f = AutoFixture(self.tmp.name, conflict=True)
        carry, upstream = git(f.repo, "rev-parse", "carry"), refs(f.upstream)
        code, out = f.run()
        self.assertEqual(code, 1, out)
        [card] = f.cards()
        text = card.read_text()
        self.assertIn("# t3code carry onto v0.1.0-nightly.2: resolve the rebase conflicts", text)
        self.assertIn("app.txt", text)
        assert_work_card(self, card, f.carry_wt)
        lag = (f.state / "lag.txt").read_text().strip()
        self.assertIn("behind the newest nightly `v0.1.0-nightly.2`", lag)
        self.assertIn(lag, text)
        self.assertEqual(git(f.repo, "rev-parse", "carry"), carry)
        self.assertEqual(refs(f.upstream), upstream)
        self.assertFalse((f.state / "pending").exists())

    def test_failing_build_queues_a_work_card(self):
        f = AutoFixture(self.tmp.name)
        (f.home / "build-fails").touch()
        code, out = f.run()
        self.assertEqual(code, 1, out)
        [card] = f.cards()
        text = card.read_text()
        self.assertIn("# t3code carry onto v0.1.0-nightly.2: the automatic build failed", text)
        self.assertIn("boom-build", text)
        assert_work_card(self, card, f.carry_wt)

    def test_open_card_takes_a_newer_nightly_once(self):
        f = AutoFixture(self.tmp.name, conflict=True)
        f.run()
        [card] = f.cards()
        card.write_text(card.read_text().replace("status: queued", "status: needs-input"))
        f.nightly("v0.1.0-nightly.3")
        code, out = f.run()
        self.assertEqual((code, f.cards()), (1, [card]), out)
        text = card.read_text()
        self.assertIn("Target: `v0.1.0-nightly.3`, a newer nightly", text)
        self.assertIn("status: needs-input", text)
        code, out = f.run()
        self.assertEqual((code, card.read_text()), (0, text), out)
        self.assertIn("behind the newest nightly `v0.1.0-nightly.3`",
                      (f.state / "lag.txt").read_text())


    def test_conflict_card_goes_to_the_card_machine_and_stays_there(self):
        f = AutoFixture(self.tmp.name, conflict=True)
        (f.queue / "_fleet").mkdir()
        (f.queue / "_fleet" / "ubuntu-hub.json").write_text('{"machine": "ubuntu-hub"}')
        code, out = f.run()
        self.assertEqual(code, 1, out)
        [card] = f.cards()
        text = card.read_text()
        self.assertIn("machine: ubuntu-hub\n", text)
        self.assertIn("offload: never\n", text)
        self.assertNotIn("Not sent to", text)
        assert_work_card(self, card, f.carry_wt)

    def test_card_says_why_when_the_card_machine_is_refused(self):
        f = AutoFixture(self.tmp.name, conflict=True)   # no _fleet: taskboard refuses the machine
        code, out = f.run()
        self.assertEqual(code, 1, out)
        [card] = f.cards()
        text = card.read_text()
        self.assertNotIn("machine:", text)
        self.assertIn("Not sent to `ubuntu-hub`, the machine with the agent", text)
        self.assertIn("no machine 'ubuntu-hub' reports", text)
        assert_work_card(self, card, f.carry_wt)

    def test_card_says_why_when_no_card_machine_is_set(self):
        f = AutoFixture(self.tmp.name, conflict=True)
        code, out = f.run(CARRY_CARD_MACHINE="")
        self.assertEqual(code, 1, out)
        [card] = f.cards()
        self.assertIn("`CARRY_CARD_MACHINE` is empty", card.read_text())

    def test_closed_conflict_card_is_built_by_the_next_run_that_day(self):
        # 12-06: the card moved `carry` onto the nightly at 06:41; with one run a day the build
        # waited for 06:30 the next day, and the swap one more night
        f = AutoFixture(self.tmp.name, conflict=True)
        code, out = f.run()
        self.assertEqual(code, 1, out)
        [card] = f.cards()
        code, out = f.run()     # an hourly run before the card closes: nothing new, no card
        self.assertEqual((code, f.cards()), (0, [card]), out)
        self.assertIn("already failed", out)
        self.assertFalse((f.state / "pending").exists())
        # the card's run: `carry` rebased onto the nightly, conflict resolved
        git(f.repo, "reset", "-q", "--hard", "v0.1.0-nightly.2")
        commit(f.repo, "app.txt", "two\nours\n", "fix")
        head = commit(f.repo, "carry.md", "notes\n", "notes")
        code, out = f.run()     # its checks are still running: no build yet
        self.assertEqual(code, 0, out)
        self.assertIn("waiting for the open carry card", out)
        self.assertFalse((f.state / "pending").exists())
        card.write_text(card.read_text().replace("status: queued", "status: done"))
        code, out = f.run()     # the card closed: the run it starts (or the hourly one) builds
        self.assertEqual((code, f.cards()), (0, [card]), out)
        pending = (f.state / "pending").read_text()
        self.assertIn("TAG=v0.1.0-nightly.2", pending)
        self.assertIn(f"SRC={head}", pending)
        self.assertIn(f"v0.1.0-nightly.2 {head} built", (f.state / "last").read_text())
        code, out = f.run()     # later hourly runs leave the build alone
        self.assertEqual(code, 0, out)
        self.assertIn("already built", out)
        self.assertEqual((f.state / "pending").read_text(), pending)

class UnitFileTest(unittest.TestCase):
    UNITS = Path(__file__).resolve().parent.parent / "systemd"
    CHECKOUT = "%h/repos/personal/t3code-carry/"

    def test_services_are_bounded_and_run_scripts_on_this_branch(self):
        services = sorted(self.UNITS.glob("*.service"))
        self.assertEqual(len(services), 4)
        tree = Path(__file__).resolve().parents[3]
        self.assertTrue((tree / "docs/fork/CARRY.md").is_file(), "the scripts belong on `carry`")
        for unit in services:
            text = unit.read_text()
            self.assertRegex(text, r"(?m)^TimeoutStartSec=\S", unit.name)
            [script] = re.findall(r"(?m)^ExecStart=(?:\S*python3 )?(\S+)", text)
            self.assertTrue(script.startswith(self.CHECKOUT), script)
            self.assertTrue((tree / script.removeprefix(self.CHECKOUT)).is_file(), script)

    def test_carry_check_runs_hourly_after_0630_and_skips_a_rebase_in_progress(self):
        timer = (self.UNITS / "t3code-carry-check.timer").read_text()
        self.assertEqual(re.findall(r"(?m)^OnCalendar=(.*)$", timer),
                         ["*-*-* 06:30:00", "*-*-* 07..23:30:00"])
        service = (self.UNITS / "t3code-carry-check.service").read_text()
        gitdir = "%h/repos/personal/t3code/.git/worktrees/t3code-carry"
        for d in ("rebase-merge", "rebase-apply"):
            self.assertIn(f"ConditionPathExists=!{gitdir}/{d}\n", service)

    def test_carry_check_timeout_outlasts_its_checks(self):
        text = (self.UNITS / "t3code-carry-check.service").read_text()
        hours = int(re.search(r"(?m)^TimeoutStartSec=(\d+)h$", text)[1])
        self.assertGreater(hours * 3600, len(carry_check.STEP3) * carry_check.STEP_TIMEOUT)

    def test_bytecode_stays_out_of_the_timers_checkout(self):
        # carry_auto.sh imports carry_check there, and carry_swap.sh refuses a dirty checkout
        tree = Path(__file__).resolve().parents[3]
        self.assertEqual(git(tree, "ls-files", "docs/fork/bin/__pycache__"), "")
        ignored = subprocess.run(["git", "-C", str(tree), "check-ignore", "-q",
                                  "docs/fork/bin/__pycache__/carry_check.cpython-313.pyc"])
        self.assertEqual(ignored.returncode, 0)


class ForkSyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        work = init(self.root / "fork-work")
        self.old = commit(work, "a.txt", "1\n", "one")
        self.origin = self.root / "origin.git"
        git(self.root, "clone", "-q", "--bare", str(work), str(self.origin))
        self.checkout = self.root / "t3code"
        git(self.root, "clone", "-q", str(self.origin), str(self.checkout))
        git(self.checkout, "config", "user.email", "you@example.com")
        git(self.checkout, "config", "user.name", "you")
        # what `gh repo sync` does to the fork: origin/main moves on upstream's behalf
        self.new = commit(work, "a.txt", "2\n", "two")
        git(work, "push", "-q", str(self.origin), "main")
        self.calls = self.root / "gh-calls"
        stub = self.root / "gh_stub.py"
        stub.write_text(GH_STUB)
        self.gh = f"{sys.executable} {stub} {self.calls}"

    def run_sync(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fork_sync.main(["--checkout", str(self.checkout), "--gh", self.gh, *extra])
        return code, out.getvalue()

    def gh_calls(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_clean_main_syncs_fork_then_fast_forwards(self):
        origin = refs(self.origin)
        code, _ = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(self.gh_calls(), ["repo sync azsarnay/t3code"])
        self.assertEqual(git(self.checkout, "rev-parse", "main"), self.new)
        self.assertEqual(refs(self.origin), origin)

    def test_dirty_main_is_not_moved(self):
        (self.checkout / "a.txt").write_text("local edit\n")
        code, out = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(git(self.checkout, "rev-parse", "main"), self.old)
        self.assertEqual((self.checkout / "a.txt").read_text(), "local edit\n")
        self.assertIn("not clean", out)

    def test_untracked_file_counts_as_dirty(self):
        (self.checkout / "scratch.txt").write_text("x\n")
        self.run_sync()
        self.assertEqual(git(self.checkout, "rev-parse", "main"), self.old)

    def test_other_branch_is_not_moved(self):
        git(self.checkout, "switch", "-q", "-c", "work")
        code, out = self.run_sync()
        self.assertEqual(code, 0)
        self.assertEqual(git(self.checkout, "rev-parse", "main"), self.old)
        self.assertEqual(git(self.checkout, "branch", "--show-current"), "work")
        self.assertIn("not on main", out)

    def test_diverged_main_fails_without_moving(self):
        local = commit(self.checkout, "b.txt", "x\n", "local commit on main")
        code, _ = self.run_sync()
        self.assertNotEqual(code, 0)
        self.assertEqual(git(self.checkout, "rev-parse", "main"), local)

    def test_dry_run_neither_syncs_nor_moves_main(self):
        code, out = self.run_sync("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(git(self.checkout, "rev-parse", "main"), self.old)
        self.assertRegex(out, r"would run: .* repo sync azsarnay/t3code")

    def test_failed_sync_leaves_main(self):
        self.gh = "false"
        code, _ = self.run_sync()
        self.assertNotEqual(code, 0)
        self.assertEqual(git(self.checkout, "rev-parse", "main"), self.old)


if __name__ == "__main__":
    unittest.main()
