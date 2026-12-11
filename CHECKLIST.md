# Gate self-check list (mapped to SPEC K1–K14)

For anyone adapting this gate, or checking that a copy of it still is one.
Every line should be answerable by running something, not by reading
intentions. The tests in `tests/test_memory_conflict_gate.py` are the
runnable form of this list.

- [ ] K1 — Feed the store a memory with no `source`, one with a field
      nobody defined, a broken JSON line, a duplicate id. Every one
      exits 3 naming the file and line. Nothing is skipped quietly, and
      no fact comes back usable from a store that did not parse.
- [ ] K2 — Two active memories, same key, `true` and `false`. `scan`
      shows both with their sources and picks no winner; `check` exits 2.
- [ ] K3 — Same key, `"true"` and `"  TRUE "`: allowed. `"true"` and
      `"yes"`: frozen. Trim and casefold are the whole normalization.
- [ ] K4 — A memory past its `valid_until` blocks `check` outright and
      sits in the frozen bucket of `list`. It is not a warning. A memory
      with no `valid_until` from 2019 still passes; nobody invented a TTL.
- [ ] K5 — Mark two active memories as contradicting each other, across
      different keys. Both keys freeze; their neighbours do not.
- [ ] K6 — Check a key nobody recorded, check anything in an empty store:
      exit 2. Point `--store` at a path that does not exist: exit 3.
      Missing never reads as permission.
- [ ] K7 — Try to resolve without `--by`, without `--reason`, with blanks,
      with an id that is not an active memory for the key: exit 3, store
      byte-identical. Resolve properly: the loser is superseded with a
      pointer, still in the file, and the key answers again.
- [ ] K8 — Revalidate with a date still in the past, or with no reason:
      refused. A name, a reason and a real new date unfreeze the fact and
      leave an audit line saying who and why.
- [ ] K9 — Run scan, resolve, check; read `audit.jsonl`. One line each,
      chained. Edit the middle line by hand: `audit` exits 2 and names
      the line, and the gate refuses to append new history onto a broken
      chain.
- [ ] K10 — After a resolution, the superseded memory joins no conflict,
      answers no check, refuses revalidation, and stays visible in `list`
      with its pointer. A key left with only superseded memories blocks.
- [ ] K11 — With no `--detector` flag, the whole flow runs offline with
      no keys and no subprocess. With one, its pairs freeze like explicit
      marks and the audit says `"source": "detector"`. Make it crash,
      hang, and print nonsense: exit 2 every time.
- [ ] K12 — Ask the MCP server for its tools. There are three, they only
      read, and there is no name on the list that unfreezes anything.
      A frozen key comes back as a structured block. After the session,
      no file has changed — not even the audit log.
- [ ] K13 — Same store, same `--now`, `scan --json` twice: byte-identical.
      The test suite passes with the network unplugged.
- [ ] K14 — One contested key, one clean, one stale: 2, 0, 2. The freeze
      is the size of the disagreement, not the size of the store.
- [ ] The demo: `bash examples/demo.sh` runs clean on a fresh clone and
      prints exactly `examples/demo-output.txt`. If it ever does not,
      one of the two is lying; find out which before shipping.
