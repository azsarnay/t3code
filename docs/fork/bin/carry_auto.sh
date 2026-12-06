#!/usr/bin/env bash
# Daily: put `carry` on the newest upstream nightly the fork has, test it, build it, and queue the
# build for the night swap (carry_swap.sh). Does nothing when that build already exists or runs.
# A rebase conflict or a failing check queues `carry` for the assistant:t3code-carry agent on
# $CARD_MACHINE (one card at a time; a newer nightly is noted on it) and stops; `carry` and T3
# are not touched. The timer runs it hourly, so a card that moves `carry` is built that day:
# a run whose key (nightly and `carry` commit) was already tried does nothing.
# Every run prints how far `carry` is behind, and writes it to $STATE/lag.txt.
# Never swaps T3, moves `carry` or pushes. Usage: carry_auto.sh [--dry-run]
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/lib.sh"
DRY=0; [ "${1:-}" = --dry-run ] && DRY=1
exec 9> "$STATE/auto.lock"; flock -n 9 || { echo "another run holds the lock"; exit 0; }

git -C "$REPO" fetch --quiet --tags upstream
git -C "$REPO" fetch --quiet --prune origin
# Only nightlies already on the fork's main: the push guard refuses upstream commits the fork lacks.
TAG=$(git -C "$REPO" tag -l 'v*-nightly.*' --merged origin/main --sort=-v:refname | sed -n 1p)   # not head: it closes the pipe and pipefail sees 141
[ -n "$TAG" ] || { echo "no nightly tag on origin/main"; exit 1; }
SRC=$(git -C "$REPO" rev-parse --verify refs/heads/carry)
KEY="$TAG $SRC"
if git -C "$REPO" merge-base --is-ancestor "$TAG" "$SRC"; then REBASE=0 BASE=$TAG
else REBASE=1 BASE=$(git -C "$REPO" describe --tags --abbrev=0 --match 'v*-nightly.*' "$SRC"); fi
LAG=$(python3 - "$DIR" "$REPO" "$SRC" "$BASE" "$TAG" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import carry_check
repo, carry, base, tag = sys.argv[2:]
print(carry_check.lag_line(repo, carry, base, tag, carry_check.origin_warning(repo, carry)))
PY
)
echo "$LAG"; [ "$DRY" = 1 ] || echo "$LAG" > "$STATE/lag.txt"
# installed: "<tag> <carry commit>" of the running build. last: the key last tried, then built|failed.
[ "$(cat "$STATE/installed" 2>/dev/null)" = "$KEY" ] && { echo "T3 already runs carry ${SRC:0:10} on $TAG"; exit 0; }
LAST=$(cat "$STATE/last" 2>/dev/null || true)
case "$LAST" in "$KEY "*) echo "carry ${SRC:0:10} on $TAG: already ${LAST##* }"; exit 0;; esac

# `carry` moved onto the nightly while a carry card is open: its run is still checking or fixing
# it, so build once the card is closed (its run starts this unit; the hourly run is the backstop)
if [ "$REBASE" = 0 ]; then
  OPEN=$(python3 - "$DIR" <<'PY' || true
import sys
sys.path.insert(0, sys.argv[1])
import carry_check
print(carry_check.open_card(carry_check.default_queue("zplug taskboard"))[0] or "")
PY
  )
  [ -z "$OPEN" ] || { echo "carry ${SRC:0:10} on $TAG: waiting for the open carry card $OPEN"; exit 0; }
fi

# `|| true`: no build of a new nightly yet makes ls fail, and pipefail would end the run here
n=$(( $( { ls -d "$SERVE/v${TAG#v}.scheduler."* 2>/dev/null || true; } | sed 's/.*\.//' | sort -n | tail -1) + 1 ))
V=${TAG#v}.scheduler.$n
LOG=$STATE/build/$V.log; mkdir -p "$STATE/build"
if [ "$DRY" = 1 ]; then echo "would build $V from carry ${SRC:0:10} (rebase onto $TAG needed: $REBASE)"; exit 0; fi
: > "$LOG"

fail() {   # fail "<card title after the tag>" "<what went wrong>"
  echo "$KEY failed" > "$STATE/last"
  python3 - "$DIR" "$CARRY_WT" "$TAG" "$LAG" "$1" "$2

\`carry\` (${SRC:0:10}) did not move and T3 was not touched. Log: $LOG

\`\`\`
$(tail -n 40 "$LOG" | sed 's/\x1b\[[0-9;]*m//g')
\`\`\`" "$CARD_MACHINE" <<'PY' || true
import sys
sys.path.insert(0, sys.argv[1])
import carry_check
carry_check.queue_carry("zplug taskboard", *sys.argv[2:])
PY
  echo "FAILED: $2"; exit 1
}

SHA=$SRC
if [ "$REBASE" = 1 ]; then
  WT=$HOME/scratch/carry-auto/$TAG
  git -C "$REPO" worktree remove --force "$WT" 2>/dev/null || true
  rm -rf "$WT"; git -C "$REPO" worktree prune
  git -C "$REPO" worktree add --quiet --detach "$WT" "$SRC"
  # carry_check.rebase takes the conflict resolutions rerere has recorded and aborts on any new conflict
  conflicts=$(python3 - "$CARRY_WT/docs/fork/bin" "$WT" "$TAG" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
import carry_check
print("\n".join(carry_check.rebase(Path(sys.argv[2]), sys.argv[3])))
PY
  )
  SHA=$(git -C "$WT" rev-parse HEAD)
  [ -n "$conflicts" ] || git -C "$REPO" range-diff "$BASE..$SRC" "$TAG..$SHA" > "$STATE/build/$V.range-diff" || true
  git -C "$REPO" worktree remove --force "$WT"
  [ -z "$conflicts" ] || { echo "rebase conflicts: $conflicts" >> "$LOG"; fail "resolve the rebase conflicts" "The rebase onto \`$TAG\` stopped on a conflict with no recorded resolution."; }
fi
git -C "$REPO" branch -f carry-next "$SHA"      # keeps the rebased commits until the swap moves carry

"$DIR/carry_build.sh" "$SHA" "$V" >> "$LOG" 2>&1 || fail "the automatic build failed" "Tests, typecheck or build failed for $V."
printf 'V=%s\nSHA=%s\nTAG=%s\nSRC=%s\n' "$V" "$SHA" "$TAG" "$SRC" > "$PENDING"
echo "$KEY built" > "$STATE/last"
echo "built $V from ${SHA:0:10}; carry_swap.sh installs it in the next quiet night hour"
