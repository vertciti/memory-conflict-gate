#!/usr/bin/env bash
# memory-conflict-gate demo, in three acts.
#
# Synthetic data modeled on the failure shape of a public issue
# (anthropics/claude-code#90604, where a silently stale memory cache made
# a user's safety rule invisible to the session). This is not a
# reproduction of that product's bug, and no real store, team or deploy
# stands behind it. Every timestamp is pinned with --now, so anyone who
# clones this repository gets this exact output, byte for byte.
#
# The exit codes are asserted, not narrated: 2 (expired rule blocks),
# 2 (conflicting memory freezes the key), 0 (a named human resolves it).
# If the gate ever stops behaving that way, this script fails.
set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONPATH="$ROOT"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
cp "$ROOT/examples/memories.jsonl" "$WORK/memories.jsonl"
cd "$WORK"

expect() {
  want="$1"; shift
  printf '$'
  for arg in "$@"; do
    case "$arg" in
      *[[:space:]]*) printf ' "%s"' "$arg" ;;
      *) printf ' %s' "$arg" ;;
    esac
  done
  printf '\n'
  "$@"
  code=$?
  echo "[exit $code]"
  if [ "$code" -ne "$want" ]; then
    echo "DEMO FAILED: expected exit $want, got $code" >&2
    exit 1
  fi
  echo
}

echo "== memory-conflict-gate demo (synthetic data) =="
echo
echo "-- Act 1: the safety rule expired six weeks ago."
echo "   A cache that quietly drops it leaves the agent believing there"
echo "   is no rule. The gate says the opposite: expired, stop, ask."
echo
expect 2 python3 -m gate check --store memories.jsonl \
  --key deploy.require_approval --now 2026-12-11T09:00:00Z

echo "   A human re-reads the policy and gives the rule a new lease."
echo "   Note what revalidation demands: a name, a reason, a new date."
echo "   There is no 'acknowledged' button."
echo
expect 0 python3 -m gate revalidate --store memories.jsonl --id m-001 \
  --valid-until 2027-03-01T00:00:00Z --by "Jiahui Miao" \
  --reason "Re-read the ops policy; the approval rule still stands." \
  --now 2026-12-11T09:05:00Z

echo "-- Act 2: two nights ago, an auto-written session summary recorded"
echo "   the opposite fact. Nobody edited the policy. The store now"
echo "   believes both things, which means it believes nothing."
echo
echo "\$ cat conflicting-memory.jsonl >> memories.jsonl"
cat "$ROOT/examples/conflicting-memory.jsonl"
cat "$ROOT/examples/conflicting-memory.jsonl" >> memories.jsonl
echo
expect 2 python3 -m gate scan --store memories.jsonl --now 2026-12-11T09:10:00Z
expect 2 python3 -m gate check --store memories.jsonl \
  --key deploy.require_approval --now 2026-12-11T09:11:00Z
echo "   Only the contested fact freezes. The rest of the store works:"
echo
expect 0 python3 -m gate check --store memories.jsonl \
  --key deploy.target --now 2026-12-11T09:12:00Z

echo "-- Act 3: a named human decides. The losing memory is not deleted;"
echo "   it is superseded, with a pointer to what replaced it, so the"
echo "   next reader can see that this argument happened."
echo
expect 0 python3 -m gate resolve --store memories.jsonl \
  --key deploy.require_approval --choose m-001 --by "Jiahui Miao" \
  --reason "The written policy outranks an auto-written session summary." \
  --now 2026-12-11T09:20:00Z
expect 0 python3 -m gate check --store memories.jsonl \
  --key deploy.require_approval --now 2026-12-11T09:21:00Z
echo "   And the whole argument, detection to decision, reads back:"
echo
expect 0 python3 -m gate audit --store memories.jsonl --now 2026-12-11T09:22:00Z

echo "demo ok: exit codes 2 (expired) -> 2 (conflict) -> 0 (resolved by name)"
