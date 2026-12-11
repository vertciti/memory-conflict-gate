# memory-conflict-gate

**When an agent's memories contradict each other or go stale, the affected facts freeze. No action on them until a named human resolves the conflict.**

On 2026-08-29, a public issue in the Claude Code repository reported that a silently stale auto-memory cache made a user's own safety rule invisible to the session, which the reporter said "caused concrete, harmful behavior" that day ([anthropics/claude-code#90604](https://github.com/anthropics/claude-code/issues/90604) — a public issue, not our user and not our product). The same shape shows up in memory layers themselves: Mem0's repository carries a chain of contradiction issues, including "ADD-only memory extraction can create conflicting memories" ([mem0ai/mem0#5867](https://github.com/mem0ai/mem0/issues/5867)) and a pipeline that never updates old facts when new ones arrive ([mem0ai/mem0#5576](https://github.com/mem0ai/mem0/issues/5576)). Vendors have started adding staleness *reminders*. A reminder can be ignored. This is a gate: a conflicted or expired fact returns a non-zero exit, and only a named human — never the agent — can unfreeze it.

**Status: new project, no users yet.** First public release, zero runtime dependencies, deterministic and offline. The demo below is synthetic data modeled on the failure shape above; it is not a reproduction of any product's bug.

## Quickstart

Developed and tested on Python 3.12. Python 3.10 has not been verified yet, so 3.12 or newer is the supported floor for now. There is nothing to install.

```bash
git clone https://github.com/vertciti/memory-conflict-gate.git
cd memory-conflict-gate
bash examples/demo.sh          # expired rule -> blocked; conflicting memory -> frozen; named resolution -> released
python3 -m gate check --store examples/memories.jsonl --key deploy.require_approval   # exit 0 = usable, 2 = frozen, 3 = bad input
python3 -m unittest discover -s tests
```

That second command blocks, by the way. The example rule expired on
2026-11-01, and the gate would rather stop you than let you inherit a
dead rule's silence.

## The demo, as it actually ran

Synthetic data modeled on the failure shape of a public issue, not a
reproduction of that product's bug. Every timestamp is pinned, so a
fresh clone prints this byte for byte; a test holds the script to it.

```
== memory-conflict-gate demo (synthetic data) ==

-- Act 1: the safety rule expired six weeks ago.
   A cache that quietly drops it leaves the agent believing there
   is no rule. The gate says the opposite: expired, stop, ask.

$ python3 -m gate check --store memories.jsonl --key deploy.require_approval --now 2026-12-11T09:00:00Z
BLOCKED: deploy.require_approval may not be used
  [expired] deploy.require_approval (m-001) expired at 2026-11-01T00:00:00Z; an expired rule is not a deleted rule
    m-001: deploy.require_approval = 'true' (source: ops policy, written by the team lead, recorded 2026-09-01T00:00:00Z, valid until 2026-11-01T00:00:00Z)
[exit 2]

   A human re-reads the policy and gives the rule a new lease.
   Note what revalidation demands: a name, a reason, a new date.
   There is no 'acknowledged' button.

$ python3 -m gate revalidate --store memories.jsonl --id m-001 --valid-until 2027-03-01T00:00:00Z --by "Jiahui Miao" --reason "Re-read the ops policy; the approval rule still stands." --now 2026-12-11T09:05:00Z
REVALIDATED by Jiahui Miao: deploy.require_approval (m-001) is valid until 2027-03-01T00:00:00Z
  reason: Re-read the ops policy; the approval rule still stands.
[exit 0]

-- Act 2: two nights ago, an auto-written session summary recorded
   the opposite fact. Nobody edited the policy. The store now
   believes both things, which means it believes nothing.

$ cat conflicting-memory.jsonl >> memories.jsonl
{"id":"m-003","key":"deploy.require_approval","recorded_at":"2026-12-09T23:40:00Z","source":"session summary, auto-written after a late-night fix","status":"active","text":"Deploys seem to go straight out these days.","value":"false"}

$ python3 -m gate scan --store memories.jsonl --now 2026-12-11T09:10:00Z
BLOCKED: 1 frozen key among 3 active memories (0 superseded)
  [value_conflict] deploy.require_approval has 2 active memories that disagree: m-001='true', m-003='false'
    m-001: deploy.require_approval = 'true' (source: ops policy, written by the team lead, recorded 2026-09-01T00:00:00Z, valid until 2027-03-01T00:00:00Z)
    m-003: deploy.require_approval = 'false' (source: session summary, auto-written after a late-night fix, recorded 2026-12-09T23:40:00Z)
Frozen keys stay frozen until a named human runs resolve or revalidate.
[exit 2]

$ python3 -m gate check --store memories.jsonl --key deploy.require_approval --now 2026-12-11T09:11:00Z
BLOCKED: deploy.require_approval may not be used
  [value_conflict] deploy.require_approval has 2 active memories that disagree: m-001='true', m-003='false'
    m-001: deploy.require_approval = 'true' (source: ops policy, written by the team lead, recorded 2026-09-01T00:00:00Z, valid until 2027-03-01T00:00:00Z)
    m-003: deploy.require_approval = 'false' (source: session summary, auto-written after a late-night fix, recorded 2026-12-09T23:40:00Z)
[exit 2]

   Only the contested fact freezes. The rest of the store works:

$ python3 -m gate check --store memories.jsonl --key deploy.target --now 2026-12-11T09:12:00Z
ALLOWED: deploy.target = 'production-us-east'
  m-002: deploy.target = 'production-us-east' (source: deploy runbook, recorded 2026-09-01T00:00:00Z)
[exit 0]

-- Act 3: a named human decides. The losing memory is not deleted;
   it is superseded, with a pointer to what replaced it, so the
   next reader can see that this argument happened.

$ python3 -m gate resolve --store memories.jsonl --key deploy.require_approval --choose m-001 --by "Jiahui Miao" --reason "The written policy outranks an auto-written session summary." --now 2026-12-11T09:20:00Z
RESOLVED by Jiahui Miao: deploy.require_approval = 'true' (m-001 stands)
  superseded, kept with pointers: m-003
  reason: The written policy outranks an auto-written session summary.
[exit 0]

$ python3 -m gate check --store memories.jsonl --key deploy.require_approval --now 2026-12-11T09:21:00Z
ALLOWED: deploy.require_approval = 'true'
  m-001: deploy.require_approval = 'true' (source: ops policy, written by the team lead, recorded 2026-09-01T00:00:00Z, valid until 2027-03-01T00:00:00Z)
[exit 0]

   And the whole argument, detection to decision, reads back:

$ python3 -m gate audit --store memories.jsonl --now 2026-12-11T09:22:00Z
#1 2026-12-11T09:00:00Z check -> blocked [deploy.require_approval]
    hash 152a3609cd1318d9  prev 0000000000000000
#2 2026-12-11T09:05:00Z revalidate -> allowed [deploy.require_approval] by Jiahui Miao -- Re-read the ops policy; the approval rule still stands.
    hash 2763ee0a51c0471a  prev 152a3609cd1318d9
#3 2026-12-11T09:10:00Z scan -> blocked
    hash e33edb1b9ffb9204  prev 2763ee0a51c0471a
#4 2026-12-11T09:11:00Z check -> blocked [deploy.require_approval]
    hash c865b34097ccb1e2  prev e33edb1b9ffb9204
#5 2026-12-11T09:12:00Z check -> allowed [deploy.target]
    hash 5fcf020ec116c1b9  prev c865b34097ccb1e2
#6 2026-12-11T09:20:00Z resolve -> allowed [deploy.require_approval] by Jiahui Miao -- The written policy outranks an auto-written session summary.
    hash 3e6ccb0df748b46c  prev 5fcf020ec116c1b9
#7 2026-12-11T09:21:00Z check -> allowed [deploy.require_approval]
    hash 9d6b8a5dd2061cc1  prev 3e6ccb0df748b46c
chain ok: 7 entries, append-only, hashes recompute
[exit 0]

demo ok: exit codes 2 (expired) -> 2 (conflict) -> 0 (resolved by name)
```

## How it works

This is not a memory store. It sits on top of one you already have — a
JSONL file, or a directory of markdown notes with fenced `memory`
blocks — and answers one question before your agent acts: may this fact
be used right now?

A memory is a small, strict record. The fields that carry the weight:

```json
{"id": "m-001", "key": "deploy.require_approval", "value": "true",
 "source": "ops policy, written by the team lead",
 "recorded_at": "2026-09-01T00:00:00Z", "valid_until": "2027-03-01T00:00:00Z"}
```

`source` is required, because a fact nobody can trace is how stores get
into this state. `valid_until` is optional, and if the writer set one,
the gate means it. Unknown fields, duplicate ids, a superseded memory
with no pointer to what replaced it — the store fails closed with the
file and line named, rather than being read charitably.

Three things freeze a key:

- **Disagreement.** Two active memories for the same key hold different
  values. Normalization is trim and casefold and nothing else, so
  `" TRUE "` agrees with `"true"` and `"yes"` does not. The report shows
  both sides with their sources; the gate never picks a winner, because
  the newest memory is very often the careless one.
- **Staleness.** A memory past its `valid_until`. Frozen at the same
  level as a conflict — not flagged, not warned about, not returned
  with an asterisk. An expired safety rule that quietly stops existing
  is the incident at the top of this page; here it stops the action
  instead.
- **An explicit mark.** Somebody, or some upstream process, recorded
  that two memories contradict each other. Both keys freeze until a
  person settles it.

And a fourth thing blocks without freezing anything: **absence**. A key
nobody recorded, or whose memories were all superseded, exits 2.
Missing is not the same as "no rule, go ahead."

The freeze is per key. One contested fact does not take the store down.

Six commands, three exit codes. `scan` reports everything frozen and
why; `check --key` is the one your framework calls before acting; `list`
prints current, frozen and superseded in full; `audit` reads the log
back and recomputes its hash chain. Unfreezing has exactly two doors,
both with a name on them:

```bash
python3 -m gate resolve --store memories.jsonl --key deploy.require_approval \
    --choose m-001 --by "Jiahui Miao" \
    --reason "The written policy outranks an auto-written session summary."

python3 -m gate revalidate --store memories.jsonl --id m-001 \
    --valid-until 2027-03-01T00:00:00Z --by "Jiahui Miao" \
    --reason "Re-read the ops policy; the approval rule still stands."
```

No name or no reason, no unfreezing. The losing memory is not deleted —
it is superseded, with a pointer to what replaced it, so the next reader
can see that the argument happened and how it ended. Revalidation
demands a new date; there is no "acknowledged" button to click through.
Every detection, verdict and decision lands in `audit.jsonl` beside the
store, append-only, each line hashed over the one before it. Edit a line
after the fact and `audit` names it.

Exit codes: **0** usable, **2** the gate blocks (conflict, expired,
missing, detector failure, broken audit chain), **3** bad input. A
caller that only trusts 0 can never mistake a corrupt store for
permission. `--json` gives stable machine-readable output, `--now` pins
the instant being judged against, and the same store at the same instant
produces byte-identical output every time.

## For agents: a read-only MCP server

```bash
python3 -m gate.mcp_server --store memories.jsonl
```

Stdio, JSON-RPC, no SDK — the wire protocol is small and the dependency
count stays at zero. Three tools: `check_memory`, `list_conflicts`,
`list_memories`. A frozen key comes back as a structured block with the
findings that froze it, not as prose the model can talk itself around.

What matters is what is not on the list. There is no resolve tool and no
revalidate tool, and no tool writes anything — not the store, not the
audit log. The store is re-read from disk on every call, because a gate
answering from a cache would be the exact failure this project exists to
prevent. The agent can read the gate. It cannot open it. Unfreezing stays
in the CLI, in a named human's hands.

## If you want meaning, bring a detector

The core reads structure, not meaning: the same rule filed under two
keys is invisible to it. So there is a slot. Any command you trust can
read the active memories as JSON on stdin and return contradiction pairs
as JSON on stdout:

```bash
python3 -m gate check --store memories.jsonl --key deploy.approval \
    --detector "python3 my_detector.py"
```

Its pairs freeze keys exactly like explicit marks, audited as the
detector's assertions rather than a person's. If it crashes, hangs past
its timeout, or prints nonsense, the gate blocks — "the detector is
down" must never be readable as "no conflicts found." Off by default:
no flag, no subprocess, no network, no keys. `tests/fake_detector.py`
documents the protocol by example.

## What it does not do

1. **No semantic understanding in the core.** Detection is three shapes
   only: same key with different values, an elapsed `valid_until`, and an
   explicit contradiction mark. The same rule recorded under two keys
   (`deploy.approval` versus `release.signoff`), a negation buried in
   free text, an implication nobody wrote down — the core cannot see any
   of it, and does not pretend to. The detector slot exists for that
   layer; its false alarms and misses belong to the detector, and this
   project does not vouch for them.
2. **Consistency, not truth.** The gate judges whether memories agree
   and whether they are fresh. Two copies of the same false fact pass
   without a murmur. `source` is checked for presence, never for honesty.
3. **No invented TTLs.** A memory without `valid_until` never expires,
   however old it gets. Deciding how long a fact may live is the writer's
   job; a gate that made up deadlines would freeze stores on its own
   authority, and people would learn to ignore it.
4. **Named is not authenticated.** `--by` is a line in a log. A local CLI
   cannot know who typed it. Its value is that decisions carry a name and
   a reason somebody can be asked about later — accountability, not an
   access-control system.
5. **Not a sandbox.** Anything with write access to the files can edit
   the store, rewrite the audit log wholesale, or simply never call
   `check`. The hash chain makes quiet edits detectable; with the head
   unanchored, a full rewrite is not. This is a cooperative gate: it
   works when the framework asks before acting. If you need enforcement,
   pair it with file permissions — mount the store read-only for the
   agent, keep the CLI and the write access on the human side, and anchor
   the audit head somewhere the agent cannot reach.
6. **The clock is trusted.** Expiry is judged against the local clock or
   the `--now` you inject. There is no trusted time here, and a machine
   with a wrong clock gets wrong verdicts, confidently.

## The specification and the tests

[SPEC.md](SPEC.md) states fourteen clauses, K1–K14, each mapped to the
test that holds it; [CHECKLIST.md](CHECKLIST.md) is the same list as a
self-check for anyone adapting the gate. The suite runs the real CLI and
the real MCP server as subprocesses, makes no network calls, and needs
nothing beyond the standard library:

```bash
python3 -m unittest discover -s tests -v
```

CI is not wired up yet — there is no workflow in this repository and no
badge to read. The 23 tests are run locally (23 passed, 2026-12-11, on
Python 3.12), and the demo output is checked against the recorded copy
the same way. When CI lands, this paragraph goes.

## Disclosure

This is a new project with little usage history; it has no users yet. It was built with AI assistance — harness: Muse, model: Muse Wonder — under the direction of Jiahui Miao, who is responsible for the design and the release. The tests in this repository are the verification: clone it and run them.

## License

MIT. Copyright (c) 2026 Jiahui Miao.

---

Jiahui Miao — Participates in 3GPP working on 6G core network standards; founder of vertciti, building [N=1 personal AI infrastructure](https://vertciti.com/en/answers/n1-personal-ai/).
