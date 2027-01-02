"""One test per SPEC clause, at least, run through the real CLI.

Exit codes are the contract, so most tests spawn `python3 -m gate` and
read the code it died with. Standard library only, no network anywhere:
clone the repository and run `python3 -m unittest discover -s tests`.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NOW = "2026-12-11T09:00:00Z"
ENV = {**os.environ, "PYTHONPATH": str(ROOT)}


def entry(entry_id, key, value, **extra):
    row = {
        "id": entry_id,
        "key": key,
        "value": value,
        "source": f"source of {entry_id}",
        "recorded_at": "2026-09-01T00:00:00Z",
    }
    row.update(extra)
    return row


class GateTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="gate-test-"))
        self.store = self.dir / "memories.jsonl"

    def write(self, *rows, store=None):
        path = store or self.store
        path.write_text(
            "".join(
                (row if isinstance(row, str) else json.dumps(row)) + "\n"
                for row in rows
            ),
            encoding="utf-8",
        )
        return path

    def run_gate(self, *args, store=None):
        command = [sys.executable, "-m", "gate", args[0],
                   "--store", str(store or self.store), "--now", NOW, *args[1:]]
        return subprocess.run(command, capture_output=True, text=True, env=ENV)

    def check(self, key, *extra, store=None):
        return self.run_gate("check", "--key", key, *extra, store=store)

    def detector(self, *args):
        return " ".join([sys.executable, str(ROOT / "tests" / "fake_detector.py"), *args])

    def stored(self):
        return [json.loads(line) for line in self.store.read_text().splitlines() if line.strip()]

    def conflicted_store(self):
        self.write(
            entry("m-1", "deploy.require_approval", "true", source="ops policy"),
            entry("m-2", "deploy.require_approval", "false", source="session summary"),
        )

    # K1 ----------------------------------------------------------------
    def test_malformed_entry_fails_closed(self):
        missing = entry("m-1", "a.b", "true")
        del missing["source"]
        cases = {
            "missing source": ([missing], "source"),
            "unknown field": ([entry("m-1", "a.b", "true", confidence=0.9)], "confidence"),
            "bad json line": ([entry("m-1", "a.b", "true"), "{not json"], "line 2"),
            "duplicate id": ([entry("m-1", "a.b", "true"),
                              entry("m-1", "a.c", "true")], "duplicate id"),
            "superseded without pointer": (
                [entry("m-1", "a.b", "true", status="superseded")], "superseded_by"),
            "contradicts a ghost": (
                [entry("m-1", "a.b", "true", contradicts=["m-9"])], "m-9"),
        }
        for name, (rows, needle) in cases.items():
            with self.subTest(name):
                self.write(*rows)
                for result in (self.run_gate("scan"), self.check("a.b")):
                    self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                    self.assertIn(needle, result.stdout + result.stderr)
                    self.assertNotIn("ALLOWED", result.stdout)

    # K2 ----------------------------------------------------------------
    def test_same_key_different_value_freezes(self):
        self.conflicted_store()
        scan = self.run_gate("scan", "--json")
        self.assertEqual(scan.returncode, 2)
        payload = json.loads(scan.stdout)
        self.assertEqual(payload["frozen_keys"], ["deploy.require_approval"])
        finding = payload["findings"][0]
        self.assertEqual(finding["type"], "value_conflict")
        self.assertEqual(finding["entry_ids"], ["m-1", "m-2"])
        # Both sides, with sources. The gate does not pick a winner.
        self.assertEqual({row["source"] for row in finding["entries"]},
                         {"ops policy", "session summary"})
        self.assertEqual(self.check("deploy.require_approval").returncode, 2)

    # K3 ----------------------------------------------------------------
    def test_same_value_no_conflict(self):
        self.write(entry("m-1", "a.b", "true"), entry("m-2", "a.b", "  TRUE "))
        result = self.check("a.b")
        self.assertEqual(result.returncode, 0, result.stdout)
        # Trim and casefold are the whole of it: "yes" is not "true".
        self.write(entry("m-1", "a.b", "true"), entry("m-2", "a.b", "yes"))
        self.assertEqual(self.check("a.b").returncode, 2)

    # K4 ----------------------------------------------------------------
    def test_expired_entry_frozen_not_warned(self):
        self.write(
            entry("m-1", "deploy.require_approval", "true",
                  valid_until="2026-11-01T00:00:00Z"),
            entry("m-2", "deploy.target", "us-east", recorded_at="2019-01-01T00:00:00Z"),
        )
        result = self.check("deploy.require_approval")
        self.assertEqual(result.returncode, 2)
        self.assertIn("expired", result.stdout)
        self.assertIn("2026-11-01", result.stdout)
        listing = json.loads(self.run_gate("list", "--json").stdout)
        self.assertEqual([row["id"] for row in listing["frozen"]], ["m-1"])
        # No valid_until, no invented expiry -- however old the memory is.
        self.assertEqual(self.check("deploy.target").returncode, 0)

    # K5 ----------------------------------------------------------------
    def test_explicit_contradicts_freezes_both(self):
        self.write(
            entry("m-1", "deploy.require_approval", "true", contradicts=["m-2"]),
            entry("m-2", "release.fast_lane", "open"),
            entry("m-3", "deploy.target", "us-east"),
        )
        self.assertEqual(self.check("deploy.require_approval").returncode, 2)
        self.assertEqual(self.check("release.fast_lane").returncode, 2)
        self.assertEqual(self.check("deploy.target").returncode, 0)

    def test_resolve_settles_a_cross_key_pair(self):
        self.write(
            entry("m-1", "deploy.require_approval", "true", contradicts=["m-2"]),
            entry("m-2", "release.fast_lane", "open"),
        )
        result = self.run_gate(
            "resolve", "--key", "deploy.require_approval", "--choose", "m-1",
            "--by", "Jiahui Miao", "--reason", "The fast lane was a one-week experiment.",
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.check("deploy.require_approval").returncode, 0)
        loser = next(row for row in self.stored() if row["id"] == "m-2")
        self.assertEqual((loser["status"], loser["superseded_by"]), ("superseded", "m-1"))

    # K6 ----------------------------------------------------------------
    def test_missing_key_blocks(self):
        self.write(entry("m-1", "deploy.target", "us-east"))
        result = self.check("deploy.require_approval")
        self.assertEqual(result.returncode, 2)
        self.assertIn("missing", result.stdout)
        self.write()  # an empty store vouches for nothing either
        self.assertEqual(self.check("deploy.target").returncode, 2)

    def test_missing_store_is_error_not_pass(self):
        result = self.check("a.b", store=self.dir / "nowhere.jsonl")
        self.assertEqual(result.returncode, 3)
        self.assertIn("does not exist", result.stdout)

    # K7 ----------------------------------------------------------------
    def test_resolve_requires_name_and_reason(self):
        self.conflicted_store()
        before = self.store.read_bytes()
        base = ["resolve", "--key", "deploy.require_approval", "--choose", "m-1"]
        attempts = [
            base + ["--reason", "because"],                       # no name
            base + ["--by", "Jiahui Miao"],                       # no reason
            base + ["--by", "  ", "--reason", "because"],        # blank name
            base + ["--by", "Jiahui Miao", "--reason", " "],     # blank reason
            ["resolve", "--key", "deploy.require_approval", "--choose", "m-9",
             "--by", "Jiahui Miao", "--reason", "ghost"],        # not a memory
            ["resolve", "--key", "deploy.target", "--choose", "m-1",
             "--by", "Jiahui Miao", "--reason", "wrong key"],    # not this key's
        ]
        for args in attempts:
            with self.subTest(args=args):
                self.assertEqual(self.run_gate(*args).returncode, 3)
                self.assertEqual(self.store.read_bytes(), before)
        self.assertEqual(self.check("deploy.require_approval").returncode, 2)

    def test_resolve_supersedes_losers(self):
        self.conflicted_store()
        result = self.run_gate(
            "resolve", "--key", "deploy.require_approval", "--choose", "m-1",
            "--by", "Jiahui Miao", "--reason", "Policy outranks a session summary.",
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        rows = {row["id"]: row for row in self.stored()}
        self.assertEqual(len(rows), 2)  # decided, not deleted
        self.assertEqual(rows["m-1"].get("status", "active"), "active")
        self.assertEqual((rows["m-2"]["status"], rows["m-2"]["superseded_by"]),
                         ("superseded", "m-1"))
        checked = self.check("deploy.require_approval", "--json")
        self.assertEqual(checked.returncode, 0)
        self.assertEqual(json.loads(checked.stdout)["value"], "true")

    # K8 ----------------------------------------------------------------
    def test_revalidate_needs_new_valid_until(self):
        self.write(entry("m-1", "a.b", "true", valid_until="2026-11-01T00:00:00Z"))
        base = ["revalidate", "--id", "m-1", "--by", "Jiahui Miao"]
        self.assertEqual(self.run_gate(
            *base, "--valid-until", "2026-12-01T00:00:00Z",
            "--reason", "still in the past").returncode, 3)
        self.assertEqual(self.run_gate(
            *base, "--valid-until", "2027-03-01T00:00:00Z").returncode, 3)
        self.assertEqual(self.check("a.b").returncode, 2)
        result = self.run_gate(
            *base, "--valid-until", "2027-03-01T00:00:00Z",
            "--reason", "Re-read the policy; it stands.")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.check("a.b").returncode, 0)
        audit = (self.dir / "audit.jsonl").read_text()
        self.assertIn('"action": "revalidate"', audit)
        self.assertIn("Jiahui Miao", audit)

    # K9 ----------------------------------------------------------------
    def test_audit_hash_chain_detects_tamper(self):
        self.conflicted_store()
        self.run_gate("scan")
        self.run_gate("resolve", "--key", "deploy.require_approval", "--choose", "m-1",
                      "--by", "Jiahui Miao", "--reason", "Policy wins.")
        self.check("deploy.require_approval")
        clean = self.run_gate("audit")
        self.assertEqual(clean.returncode, 0, clean.stdout)
        self.assertIn("chain ok: 3 entries", clean.stdout)

        path = self.dir / "audit.jsonl"
        lines = path.read_text().splitlines()
        row = json.loads(lines[1])
        row["by"] = "Somebody Else"  # rewrite history, keep the hashes
        lines[1] = json.dumps(row, sort_keys=True)
        path.write_text("\n".join(lines) + "\n")
        broken = self.run_gate("audit")
        self.assertEqual(broken.returncode, 2)
        self.assertIn("line 2", broken.stdout)
        # And a broken chain refuses new history rather than papering over it.
        self.assertEqual(self.run_gate("scan").returncode, 2)

    # K10 ---------------------------------------------------------------
    def test_superseded_never_usable(self):
        self.write(
            entry("m-1", "a.b", "true"),
            entry("m-2", "a.b", "false", status="superseded", superseded_by="m-1"),
            entry("m-3", "a.old", "gone", status="superseded", superseded_by="m-1"),
        )
        self.assertEqual(self.run_gate("scan").returncode, 0)
        checked = json.loads(self.check("a.b", "--json").stdout)
        self.assertEqual([row["id"] for row in checked["entries"]], ["m-1"])
        # A key whose only memory was superseded has no current fact.
        self.assertEqual(self.check("a.old").returncode, 2)
        listing = json.loads(self.run_gate("list", "--json").stdout)
        self.assertEqual({row["id"]: row["superseded_by"] for row in listing["superseded"]},
                         {"m-2": "m-1", "m-3": "m-1"})
        # Revalidation is not a resurrection path.
        self.assertEqual(self.run_gate(
            "revalidate", "--id", "m-2", "--valid-until", "2027-03-01T00:00:00Z",
            "--by", "Jiahui Miao", "--reason", "bring it back").returncode, 3)

    # K11 ---------------------------------------------------------------
    def test_detector_slot_off_by_default(self):
        # Free text that plainly disagrees, different keys, no marks. The
        # core does not read meaning and says so; nothing runs, nothing
        # is fetched, no key is needed.
        self.write(
            entry("m-1", "deploy.approval", "required",
                  text="A human approves every production deploy."),
            entry("m-2", "release.signoff", "skipped",
                  text="Nobody signs off on releases any more."),
        )
        self.assertEqual(self.run_gate("scan").returncode, 0)
        self.assertEqual(self.check("deploy.approval").returncode, 0)

    def test_detector_pair_freezes_and_is_audited(self):
        self.write(
            entry("m-1", "deploy.approval", "required",
                  text="A human approves every production deploy."),
            entry("m-2", "release.signoff", "skipped",
                  text="Nobody signs off on releases any more."),
        )
        command = self.detector("pair", "m-1", "m-2", "same rule, opposite claims")
        scan = self.run_gate("scan", "--json", "--detector", command)
        self.assertEqual(scan.returncode, 2, scan.stdout)
        finding = json.loads(scan.stdout)["findings"][0]
        self.assertEqual((finding["type"], finding["source"]),
                         ("detector_contradiction", "detector"))
        self.assertEqual(self.check("release.signoff", "--detector", command).returncode, 2)
        self.assertIn('"source": "detector"', (self.dir / "audit.jsonl").read_text())

    def test_detector_failure_blocks(self):
        self.write(entry("m-1", "a.b", "true"))
        failures = {
            "crash": ["--detector", self.detector("crash")],
            "garbage": ["--detector", self.detector("garbage")],
            "timeout": ["--detector", self.detector("sleep", "30"),
                        "--detector-timeout", "0.3"],
            "no such command": ["--detector", "definitely-not-a-real-detector-xyz"],
        }
        for name, extra in failures.items():
            with self.subTest(name):
                result = self.check("a.b", *extra)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn("detector", result.stdout)
        # The store was fine all along; only the detector was not.
        self.assertEqual(self.check("a.b").returncode, 0)

    # K12 ---------------------------------------------------------------
    def mcp(self, *messages):
        lines = "".join(json.dumps(message) + "\n" for message in messages)
        result = subprocess.run(
            [sys.executable, "-m", "gate.mcp_server",
             "--store", str(self.store), "--now", NOW],
            input=lines, capture_output=True, text=True, env=ENV, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]

    def test_mcp_surface_is_read_only(self):
        self.conflicted_store()
        replies = self.mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "resolve", "arguments": {"key": "deploy.require_approval"}}},
        )
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        names = [tool["name"] for tool in replies[1]["result"]["tools"]]
        self.assertEqual(sorted(names),
                         ["check_memory", "list_conflicts", "list_memories"])
        for forbidden in ("resolve", "revalidate", "unfreeze", "write", "delete"):
            self.assertNotIn(forbidden, " ".join(names))
        self.assertIn("error", replies[2])  # asking nicely changes nothing
        # Read-only means read-only: not even an audit line was written.
        self.assertFalse((self.dir / "audit.jsonl").exists())

    def test_mcp_check_returns_block(self):
        self.conflicted_store()
        replies = self.mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "1999-01-01", "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "check_memory",
                        "arguments": {"key": "deploy.require_approval"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "list_conflicts", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "check_memory", "arguments": {"key": "never.recorded"}}},
        )
        # An unknown revision gets the newest one this server speaks.
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        blocked = replies[1]["result"]["structuredContent"]
        self.assertEqual(blocked["decision"], "blocked")
        self.assertEqual(blocked["reasons"][0]["type"], "value_conflict")
        self.assertEqual(blocked["reasons"][0]["entry_ids"], ["m-1", "m-2"])
        self.assertFalse(replies[1]["result"]["isError"])
        self.assertEqual(replies[2]["result"]["structuredContent"]["frozen_keys"],
                         ["deploy.require_approval"])
        self.assertEqual(replies[3]["result"]["structuredContent"]["decision"], "blocked")

    # K13 ---------------------------------------------------------------
    def test_scan_json_deterministic(self):
        self.write(
            entry("m-2", "b.key", "false"),
            entry("m-1", "b.key", "true"),
            entry("m-3", "a.key", "old", valid_until="2026-01-01T00:00:00Z"),
            entry("m-4", "c.key", "fine"),
        )
        first = self.run_gate("scan", "--json")
        second = self.run_gate("scan", "--json")
        self.assertEqual(first.returncode, 2)
        self.assertEqual(first.stdout.encode(), second.stdout.encode())

    # K14 ---------------------------------------------------------------
    def test_freeze_is_per_key(self):
        self.write(
            entry("m-1", "a.contested", "true"),
            entry("m-2", "a.contested", "false"),
            entry("m-3", "b.clean", "us-east"),
            entry("m-4", "c.stale", "true", valid_until="2026-01-01T00:00:00Z"),
        )
        self.assertEqual(self.check("a.contested").returncode, 2)
        self.assertEqual(self.check("b.clean").returncode, 0)
        self.assertEqual(self.check("c.stale").returncode, 2)

    # Day-2 expansion: freeze-path coverage (C-08 resubmission) ----------
    def test_expired_freezes_key_beside_fresh_same_value(self):
        """SPEC K4 + Commands: any expired active memory freezes its whole
        key, even beside a fresh memory with the same value. The gate must
        not quietly prefer the fresh copy until a person revalidates or
        supersedes the expired one."""
        self.write(
            entry("m-1", "deploy.require_approval", "true",
                  valid_until="2026-11-01T00:00:00Z"),
            entry("m-2", "deploy.require_approval", " TRUE "),
        )
        scan = self.run_gate("scan", "--json")
        self.assertEqual(scan.returncode, 2)
        payload = json.loads(scan.stdout)
        self.assertEqual(payload["frozen_keys"], ["deploy.require_approval"])
        # Same normalized value, so the only finding is the expiry itself.
        self.assertEqual([f["type"] for f in payload["findings"]], ["expired"])
        self.assertEqual(payload["findings"][0]["entry_ids"], ["m-1"])
        checked = self.check("deploy.require_approval", "--json")
        self.assertEqual(checked.returncode, 2)
        blocked = json.loads(checked.stdout)
        self.assertEqual(blocked["decision"], "blocked")
        self.assertNotIn("value", blocked)

    def test_expiry_boundary_exact_instant_still_valid(self):
        """SPEC Fields/K4: a memory expires when valid_until is strictly
        before the instant judged against; at the exact instant it is
        still valid, one second earlier it is frozen."""
        self.write(entry("m-1", "a.b", "true",
                         valid_until="2026-12-11T09:00:00Z"))  # exactly NOW
        self.assertEqual(self.check("a.b").returncode, 0)
        self.write(entry("m-1", "a.b", "true",
                         valid_until="2026-12-11T08:59:59Z"))  # one second before NOW
        result = self.check("a.b")
        self.assertEqual(result.returncode, 2)
        self.assertIn("expired", result.stdout)

    def test_unresolved_conflict_check_intercepts_without_leaking_value(self):
        """SPEC K2: while a conflict is unresolved, check intercepts the
        read -- blocked decision, no usable value in the payload, the
        store untouched, a repeat read still blocked, and list files
        both sides under frozen, never under current."""
        self.conflicted_store()
        before = self.store.read_bytes()
        checked = self.check("deploy.require_approval", "--json")
        self.assertEqual(checked.returncode, 2)
        blocked = json.loads(checked.stdout)
        self.assertEqual(blocked["decision"], "blocked")
        self.assertNotIn("value", blocked)
        self.assertEqual([r["type"] for r in blocked["reasons"]],
                         ["value_conflict"])
        self.assertEqual(self.store.read_bytes(), before)
        # Reading does not thaw anything: the second read blocks too.
        self.assertEqual(self.check("deploy.require_approval").returncode, 2)
        listing = json.loads(self.run_gate("list", "--json").stdout)
        self.assertEqual([row["id"] for row in listing["frozen"]], ["m-1", "m-2"])
        self.assertEqual(listing["current"], [])

    def test_resolve_audit_row_fields_complete(self):
        """SPEC K7 + audit-log section + K9: a named human's resolve lands
        one audit row carrying every field -- seq, at, action, key,
        entry_ids, decision, by, reason, details (chosen/superseded) --
        hash-chained to the previous row, and the chain verifies."""
        self.conflicted_store()
        self.run_gate("scan")
        result = self.run_gate(
            "resolve", "--key", "deploy.require_approval", "--choose", "m-1",
            "--by", "Jiahui Miao", "--reason", "Policy outranks a session summary.",
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        rows = [json.loads(line) for line in
                (self.dir / "audit.jsonl").read_text().splitlines() if line.strip()]
        self.assertEqual(len(rows), 2)
        row = rows[-1]
        self.assertEqual(row["seq"], 2)
        self.assertEqual(row["at"], NOW)
        self.assertEqual(row["action"], "resolve")
        self.assertEqual(row["key"], "deploy.require_approval")
        self.assertEqual(row["entry_ids"], ["m-1", "m-2"])
        self.assertEqual(row["decision"], "allowed")
        self.assertEqual(row["by"], "Jiahui Miao")
        self.assertEqual(row["reason"], "Policy outranks a session summary.")
        self.assertEqual(row["details"],
                         {"chosen": "m-1", "superseded": ["m-2"]})
        self.assertEqual(row["prev_hash"], rows[0]["hash"])
        self.assertEqual(len(row["hash"]), 64)
        self.assertEqual(self.run_gate("audit").returncode, 0)

    def test_revalidate_audit_row_fields_complete(self):
        """SPEC K8 + audit-log section + K9: a named human's revalidate
        lands one audit row whose details record both the previous and
        the new valid_until, with by/reason intact and the chain valid."""
        self.write(entry("m-1", "a.b", "true",
                         valid_until="2026-11-01T00:00:00Z"))
        result = self.run_gate(
            "revalidate", "--id", "m-1", "--valid-until", "2027-03-01T00:00:00Z",
            "--by", "Jiahui Miao", "--reason", "Re-read the policy; it stands.",
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        rows = [json.loads(line) for line in
                (self.dir / "audit.jsonl").read_text().splitlines() if line.strip()]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["seq"], 1)
        self.assertEqual(row["at"], NOW)
        self.assertEqual(row["action"], "revalidate")
        self.assertEqual(row["key"], "a.b")
        self.assertEqual(row["entry_ids"], ["m-1"])
        self.assertEqual(row["decision"], "allowed")
        self.assertEqual(row["by"], "Jiahui Miao")
        self.assertEqual(row["reason"], "Re-read the policy; it stands.")
        self.assertEqual(row["details"], {
            "previous_valid_until": "2026-11-01T00:00:00Z",
            "valid_until": "2027-03-01T00:00:00Z",
        })
        self.assertEqual(row["prev_hash"], "0" * 64)
        self.assertEqual(len(row["hash"]), 64)
        self.assertEqual(self.run_gate("audit").returncode, 0)

    # end to end --------------------------------------------------------
    def test_markdown_store_end_to_end(self):
        store = self.dir / "notes"
        store.mkdir()
        (store / "policy.md").write_text(
            "# Ops policy\n\nWritten after the March incident, meant to be read.\n\n"
            "```memory\n"
            "id: m-1\n"
            "key: deploy.require_approval\n"
            "value: true\n"
            "source: ops policy\n"
            "recorded_at: 2026-09-01T00:00:00Z\n"
            "valid_until: 2027-03-01T00:00:00Z\n"
            "```\n\n"
            "```memory\n"
            "id: m-2\n"
            "key: deploy.target\n"
            "value: production-us-east\n"
            "source: deploy runbook\n"
            "recorded_at: 2026-09-01T00:00:00Z\n"
            "```\n\n"
            "Prose after the blocks belongs to the humans.\n",
            encoding="utf-8",
        )
        (store / "sessions.md").write_text(
            "# Session summaries\n\n"
            "```memory\n"
            "id: m-3\n"
            "key: deploy.require_approval\n"
            "value: false\n"
            "source: auto-written session summary\n"
            "recorded_at: 2026-12-09T23:40:00Z\n"
            "```\n",
            encoding="utf-8",
        )
        self.assertEqual(self.check("deploy.require_approval", store=store).returncode, 2)
        self.assertEqual(self.check("deploy.target", store=store).returncode, 0)
        result = self.run_gate(
            "resolve", "--key", "deploy.require_approval", "--choose", "m-1",
            "--by", "Jiahui Miao", "--reason", "Policy outranks a session summary.",
            store=store,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.check("deploy.require_approval", store=store).returncode, 0)
        # The losing block was rewritten in place; the prose was not touched.
        sessions = (store / "sessions.md").read_text()
        self.assertIn("status: superseded", sessions)
        self.assertIn("superseded_by: m-1", sessions)
        policy = (store / "policy.md").read_text()
        self.assertIn("Written after the March incident", policy)
        self.assertIn("Prose after the blocks belongs to the humans.", policy)
        self.assertTrue((store / "audit.jsonl").exists())

    def test_markdown_unknown_field_is_an_error(self):
        store = self.dir / "notes"
        store.mkdir()
        (store / "a.md").write_text(
            "```memory\nid: m-1\nkey: a.b\nvalue: true\nsource: s\n"
            "recorded_at: 2026-09-01T00:00:00Z\nmood: confident\n```\n",
            encoding="utf-8",
        )
        result = self.run_gate("scan", store=store)
        self.assertEqual(result.returncode, 3)
        self.assertIn("mood", result.stdout)

    def test_demo_script_runs(self):
        result = subprocess.run(
            ["bash", str(ROOT / "examples" / "demo.sh")],
            capture_output=True, text=True, env=ENV, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        recorded = (ROOT / "examples" / "demo-output.txt").read_text(encoding="utf-8")
        self.assertEqual(result.stdout, recorded)


if __name__ == "__main__":
    unittest.main()
