# memory-conflict-gate — specification

This is not a memory store and not a memory engine. It sits on top of a
store you already have — a JSONL file or a directory of markdown notes —
and answers one question: **may this fact be used right now?**

Three things make the answer no. Two active memories for the same key
disagree. A memory has outlived the date its writer gave it. Or somebody
marked two memories as contradicting each other. In each case the
affected keys freeze: `check` exits non-zero, and whatever called it —
an agent framework, a script, CI — is expected to stop. Only a named
human unfreezes anything, by deciding which memory stands (`resolve`) or
by re-checking a stale fact and giving it a new date (`revalidate`).
Every detection, decision and unfreezing lands in an append-only audit
log with a hash chain.

The MCP server is deliberately read-only. An agent can ask the gate
anything and change nothing.

## The store

`--store` takes either:

- a `.jsonl` file — one memory per line, the canonical form; or
- a directory — every `*.md` file under it (recursively, hidden paths
  skipped) is searched for fenced code blocks tagged `memory`, one memory per
  block, `field: value` lines inside. This is not YAML. The parser knows
  the ten fields below and errors on anything else rather than guessing.
  `contradicts` is a comma-separated list of ids; every other value is
  the rest of its line, colons included. Prose outside the blocks is
  never read and never touched.

Both forms are writable. JSONL is rewritten atomically (temporary file in
the same directory, then rename), entry order preserved. In markdown,
only the blocks that changed are rewritten, in place, in their own files;
the surrounding prose stays byte for byte what it was. A decision that
touches several markdown files writes them one at a time — each file is
atomic, the set is not a transaction. That is the honest limit of a
notes directory, and the audit log records what the decision was either
way.

### Fields

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | unique in the store, stable for the memory's life |
| `key` | yes | the fact's name, e.g. `deploy.require_approval` |
| `value` | yes | a string; this is what gets compared |
| `text` | no | free-text explanation; never part of any decision |
| `source` | yes | where this came from — a policy, a person, a session summary |
| `recorded_at` | yes | ISO 8601 |
| `valid_until` | no | ISO 8601; after this instant the fact freezes |
| `status` | no | `active` (default) or `superseded` |
| `superseded_by` | when superseded | id of the memory that replaced this one |
| `contradicts` | no | ids this memory is asserted to contradict |

`schema/memory-entry.schema.json` says the same thing in JSON Schema.
Timestamps without an offset are read as UTC. A memory expires when
`valid_until` is strictly before the instant being judged against; at
the exact instant it is still valid.

Value comparison normalizes exactly two things: leading and trailing
whitespace is trimmed, and case is folded. That is the whole list.
`" TRUE "` equals `"true"`. `"yes"` does not equal `"true"`, `"us-east-1"`
does not equal `"us_east_1"`, and the gate will freeze the key and let a
person say which spelling is the fact.

## Commands and exit codes

```
python3 -m gate scan       --store <path> [--now <ISO 8601>] [--json]
python3 -m gate check      --store <path> --key <key>
python3 -m gate list       --store <path>
python3 -m gate resolve    --store <path> --key <key> --choose <id> --by <name> --reason <words>
python3 -m gate revalidate --store <path> --id <id> --valid-until <ISO 8601> --by <name> --reason <words>
python3 -m gate audit      --store <path>
python3 -m gate.mcp_server --store <path>
```

Every command accepts `--now` (judge against this instant instead of the
clock — how the tests and the demo stay reproducible), `--json`
(machine-readable, stable key order), `--audit <path>` (audit log
location; default `audit.jsonl` beside the store — in the same directory
as a JSONL file, inside a markdown store), and the detector flags below.

| Exit | Meaning |
|---|---|
| 0 | usable, clean, or done |
| 2 | the gate blocks: conflict, expired, missing key, detector failure, broken audit chain |
| 3 | bad input: unparseable store, missing field, unknown field, duplicate id, missing store path, unusable arguments |

2 and 3 are both non-zero on purpose. A caller that checks only for 0
can never mistake a corrupt store for permission.

Per command:

- **scan** reports every finding in the store with both sides' ids,
  values and sources; exits 2 if anything is frozen, 0 if clean.
- **check** answers for one key. Allowed means at least one active
  memory, no finding touches the key, and the value is returned with its
  sources. A key with no active memory blocks: missing is not the same
  as "no rule, go ahead."
- **list** prints the store in three buckets — current, frozen (with
  the finding types that froze each key), superseded (with pointers).
  It exits 0 for any readable store; it is a report, not a verdict.
- **resolve** is a named human picking the memory that stands. The other
  active memories for the key are superseded with a pointer to the
  winner — and so is any active memory standing in an explicit or
  detector contradiction pair with the winner, including pairs across
  keys, because otherwise those could never be settled at all. Nothing
  is deleted. If the key is still frozen afterwards (the winner itself
  is expired, say), the decision is recorded and the command exits 2
  and says why. Resolving a memory with no rival is an input error.
- **revalidate** gives an active memory a new `valid_until`, which must
  be after the instant being judged against. There is no acknowledgement
  path: a name, a reason and a new date, or the fact stays frozen.
  Superseded memories cannot be revalidated.
- **audit** reads the log back and recomputes the chain. A broken chain
  exits 2 and names the line.

Any expired active memory freezes its whole key, even beside a fresh
memory with the same value. The store contains a fact whose writer said
"not after this date"; until a person revalidates or supersedes it, the
gate will not quietly prefer the other copy.

`scan`, `check`, `resolve` and `revalidate` append to the audit log.
`list` and `audit` do not — the command that verifies the chain should
not be writing to it. Before `resolve` or `revalidate` changes anything,
the chain is verified and the detector, if configured, is run; a broken
chain or a failing detector refuses the change rather than leaving a
store that moved without a record.

## The audit log

One JSON object per line, append-only:

```json
{"seq": 6, "at": "2026-12-11T09:20:00Z", "action": "resolve",
 "key": "deploy.require_approval", "entry_ids": ["m-001", "m-003"],
 "decision": "allowed", "by": "Jiahui Miao",
 "reason": "The written policy outranks an auto-written session summary.",
 "details": {"chosen": "m-001", "superseded": ["m-003"]},
 "prev_hash": "…", "hash": "…"}
```

`hash` is SHA-256 over `prev_hash` concatenated with the canonical JSON
of the row without its `hash` field (keys sorted, no optional
whitespace, UTF-8). The first row's `prev_hash` is 64 zeros. Verification
checks the sequence numbers, the linkage and every hash, and stops at
the first line that fails. Editing a row after the fact is detectable.
Rewriting the entire chain from scratch is not — see the boundaries
below; anchor the head hash somewhere else if that matters to you.

## The detector slot (K11)

The core detects structure, not meaning. If you want meaning, bring your
own detector — any command, any vendor, any model, or a shell script
with strong opinions:

```
python3 -m gate check --store memories.jsonl --key deploy.approval \
    --detector "python3 my_detector.py" --detector-timeout 10
```

The command is split like a shell line and run without a shell. It reads
one JSON object on stdin, `{"now": …, "entries": [active memories]}`,
and writes one JSON object on stdout:

```json
{"contradictions": [{"a": "m-1", "b": "m-2", "note": "same rule, opposite claims"}]}
```

Reported pairs freeze both keys exactly like an explicit `contradicts`
mark, and the audit log records `"source": "detector"` so a reader can
tell a model's assertion from a person's. A detector that crashes, times
out (default 10 seconds), prints non-JSON, or names an id that is not an
active memory blocks the command with exit 2. "The detector is down" must
never be readable as "no conflicts found." Off by default; with no
`--detector` flag nothing is executed, fetched or keyed.

`tests/fake_detector.py` is a working example of the protocol that takes
its orders from argv, which is how the tests stay deterministic.

## The MCP server (K12)

`python3 -m gate.mcp_server --store <path>` speaks MCP over stdio:
newline-delimited JSON-RPC 2.0, `initialize`, `ping`, `tools/list`,
`tools/call`, written against the wire protocol with no SDK. It negotiates
protocol revisions `2025-06-18`, `2025-03-26` and `2024-11-05` — a client
asking for one of those gets it back; anything else gets `2025-06-18`.

Three tools, all read-only:

- `check_memory` — the structured decision for one key: allowed with the
  value and sources, or blocked with the findings that froze it.
- `list_conflicts` — every frozen key and why.
- `list_memories` — current, frozen and superseded, optionally one bucket.

There is no resolve tool and no revalidate tool, and no tool writes
anything — not the store, not the audit log. The store is re-read from
disk on every call, because a gate answering from a cache would be the
exact failure this project exists to prevent. A blocked decision is a
normal structured result, not a protocol error; a malformed store comes
back as a tool error naming the problem. `--now` and `--detector` are
accepted at startup, by whoever configures the server — the agent on the
other end cannot reach them.

## Clauses

Each clause is a test in `tests/test_memory_conflict_gate.py`, named in
the right-hand column. If the code and this table ever disagree, the
table is the specification and the code has a bug.

| # | Clause | Test |
|---|---|---|
| K1 | A malformed store fails closed. Missing `source`, unknown field, bad JSON line, duplicate id, superseded without a pointer, `contradicts` pointing at nothing: exit 3, naming the file and line. Bad entries are never skipped, and a bad store yields no "usable" verdicts. | `test_malformed_entry_fails_closed` |
| K2 | Same key, active memories, different values: the key freezes. The report carries both sides with sources and picks no winner. | `test_same_key_different_value_freezes` |
| K3 | Same value is not a conflict, trim and casefold included — and nothing beyond trim and casefold. | `test_same_value_no_conflict` |
| K4 | Expired means frozen, at the same level as a conflict. An expired fact is never returned as usable and never reduced to a warning line. No `valid_until`, no expiry. | `test_expired_entry_frozen_not_warned` |
| K5 | An explicit `contradicts` mark between active memories freezes both keys, same key or not. The mark is somebody's assertion; the gate honours it without judging it. | `test_explicit_contradicts_freezes_both` |
| K6 | Missing blocks. An unknown key, an empty store, a key whose memories are all superseded: exit 2. A store path that does not exist: exit 3. Never 0. | `test_missing_key_blocks`, `test_missing_store_is_error_not_pass` |
| K7 | Unfreezing by decision takes a name and a reason. Missing or blank either, or choosing a memory that is not active for that key: exit 3 and the store is untouched. A real resolution supersedes the losers with pointers and deletes nothing. | `test_resolve_requires_name_and_reason`, `test_resolve_supersedes_losers` |
| K8 | Revalidation is not a nod. It takes a name, a reason and a `valid_until` that is actually in the future. | `test_revalidate_needs_new_valid_until` |
| K9 | The audit log is append-only with a hash chain, and an edited line is detected and named. A broken chain refuses new entries. | `test_audit_hash_chain_detects_tamper` |
| K10 | Superseded memories never come back. They join no conflict, answer no check, cannot be revalidated, and stay visible with their pointers. The current fact is unique; the argument stays readable. | `test_superseded_never_usable` |
| K11 | Meaning is an optional slot, off by default, bound to no vendor and no key. Detector pairs freeze like explicit marks and are audited as the detector's. Detector failure of any shape blocks. | `test_detector_slot_off_by_default`, `test_detector_pair_freezes_and_is_audited`, `test_detector_failure_blocks` |
| K12 | The MCP surface is read-only: three tools, structured blocks, no way to unfreeze, no writes at all. | `test_mcp_surface_is_read_only`, `test_mcp_check_returns_block` |
| K13 | Deterministic and offline. Same store, same `--now`, byte-identical `scan --json`, twice. The test suite makes no network calls. | `test_scan_json_deterministic` |
| K14 | The freeze is per key. One contested fact does not take the store down with it. | `test_freeze_is_per_key` |

Plus the two ends of the thing: a markdown store exercised end to end
(`test_markdown_store_end_to_end`) and the demo script run for real and
compared byte for byte with its recorded output (`test_demo_script_runs`).

## What this does not do

These boundaries are part of the specification. They are repeated in the
README, and no summary of this project should soften them.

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
