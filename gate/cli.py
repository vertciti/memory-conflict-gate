"""Command line: scan, check, list, resolve, revalidate, audit.

Exit codes are the product. 0 means usable, 2 means the gate blocks
(conflict, expired, missing, detector failure, broken audit chain),
3 means the input was wrong. Callers should treat anything but 0 as
"do not act on this fact".
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone

from . import __version__
from .core import (
    BlockedError,
    InputError,
    append_audit,
    audit_path_for,
    check_payload,
    evaluate,
    format_time,
    list_payload,
    load_store,
    parse_time,
    scan_payload,
    verify_audit,
)

AUDITED = ("scan", "check", "resolve", "revalidate")


class GateArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse defaults to exit 2, which here means "gate blocks".
        # A mistyped flag is bad input, and bad input is 3.
        self.print_usage(sys.stderr)
        print(f"error: {message}", file=sys.stderr)
        raise SystemExit(3)


def build_parser():
    parser = GateArgumentParser(
        prog="python3 -m gate",
        description=(
            "Freeze an agent's facts when its memories contradict each "
            "other or go stale, until a named human resolves them."
        ),
    )
    parser.add_argument("--version", action="version", version=__version__)
    common = GateArgumentParser(add_help=False)
    common.add_argument(
        "--store", required=True,
        help="a .jsonl file, or a directory of markdown files with ```memory blocks",
    )
    common.add_argument("--now", help="ISO 8601 instant to judge against (default: the clock)")
    common.add_argument("--json", action="store_true", help="machine-readable output, stable key order")
    common.add_argument("--audit", help="audit log path (default: audit.jsonl beside the store)")
    common.add_argument(
        "--detector",
        help="optional external detector command; reads entries as JSON on "
             "stdin, writes contradiction pairs as JSON on stdout (off by default)",
    )
    common.add_argument("--detector-timeout", type=float, default=10.0,
                        help="seconds before the detector is declared failed (default 10)")

    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("scan", parents=[common],
                        help="report every conflict and expired fact in the store")
    check = commands.add_parser("check", parents=[common],
                                help="may this fact be used right now? the exit code answers")
    check.add_argument("--key", required=True)
    commands.add_parser("list", parents=[common],
                        help="current, frozen and superseded memories, in full")
    resolve = commands.add_parser(
        "resolve", parents=[common],
        help="a named human picks the current memory; the rest are superseded, never deleted",
    )
    resolve.add_argument("--key", required=True)
    resolve.add_argument("--choose", required=True, help="id of the memory that stands")
    resolve.add_argument("--by", required=True, help="who decided, by name")
    resolve.add_argument("--reason", required=True, help="why, in words a reader can audit")
    revalidate = commands.add_parser(
        "revalidate", parents=[common],
        help="a named human re-checks a fact and gives it a new valid_until",
    )
    revalidate.add_argument("--id", required=True)
    revalidate.add_argument("--valid-until", required=True)
    revalidate.add_argument("--by", required=True)
    revalidate.add_argument("--reason", required=True)
    commands.add_parser("audit", parents=[common],
                        help="read the audit log back and verify its hash chain")
    return parser


class Context:
    def __init__(self, args):
        self.args = args
        self.now = parse_time(args.now, "--now") if args.now else datetime.now(timezone.utc)
        self.store = load_store(args.store)
        self.audit_path = audit_path_for(self.store, args.audit)

    def evaluate(self):
        return evaluate(self.store, self.now, self.args.detector, self.args.detector_timeout)

    def check_chain(self):
        _, error = verify_audit(self.audit_path)
        if error:
            raise BlockedError(
                f"audit chain is broken at {error}; refusing to change the store"
            )

    def log(self, action, decision, **kwargs):
        return append_audit(self.audit_path, at=self.now, action=action,
                            decision=decision, **kwargs)


def _evidence_lines(entries, indent="    "):
    lines = []
    for entry in entries:
        line = (
            f"{indent}{entry['id']}: {entry['key']} = {entry['value']!r} "
            f"(source: {entry['source']}, recorded {entry['recorded_at']}"
        )
        if "valid_until" in entry:
            line += f", valid until {entry['valid_until']}"
        if "superseded_by" in entry:
            line += f", superseded by {entry['superseded_by']}"
        lines.append(line + ")")
    return lines


def _finding_lines(findings):
    lines = []
    for finding in findings:
        lines.append(f"  [{finding['type']}] {finding['message']}")
        lines.extend(_evidence_lines(finding["entries"]))
    return lines


def command_scan(ctx):
    evaluation = ctx.evaluate()
    payload = scan_payload(ctx.store, evaluation)
    ctx.log(
        "scan", payload["decision"],
        entry_ids=[item for f in evaluation.findings for item in f["entry_ids"]],
        details={
            "frozen_keys": payload["frozen_keys"],
            "findings": [
                {"type": f["type"], "keys": f["keys"], "entry_ids": f["entry_ids"],
                 **({"source": f["source"]} if "source" in f else {})}
                for f in evaluation.findings
            ],
        },
    )
    counts = payload["counts"]
    if evaluation.findings:
        lines = [
            f"BLOCKED: {counts['frozen_keys']} frozen "
            f"{'key' if counts['frozen_keys'] == 1 else 'keys'} among "
            f"{counts['active']} active memories ({counts['superseded']} superseded)"
        ]
        lines.extend(_finding_lines(evaluation.findings))
        lines.append("Frozen keys stay frozen until a named human runs resolve or revalidate.")
    else:
        lines = [
            f"CLEAN: {counts['active']} active memories, no conflicts, "
            f"nothing expired ({counts['superseded']} superseded)"
        ]
    return (2 if evaluation.findings else 0), payload, lines


def command_check(ctx):
    evaluation = ctx.evaluate()
    payload = check_payload(ctx.store, evaluation, ctx.args.key)
    ctx.log(
        "check", payload["decision"], key=ctx.args.key,
        entry_ids=[entry["id"] for entry in payload.get("entries", [])]
        or [item for f in payload.get("reasons", []) for item in f["entry_ids"]],
        details={"reasons": [f["type"] for f in payload.get("reasons", [])]},
    )
    if payload["decision"] == "allowed":
        lines = [f"ALLOWED: {ctx.args.key} = {payload['value']!r}"]
        lines.extend(_evidence_lines(payload["entries"], indent="  "))
        return 0, payload, lines
    lines = [f"BLOCKED: {ctx.args.key} may not be used"]
    lines.extend(_finding_lines(payload["reasons"]))
    return 2, payload, lines


def command_list(ctx):
    payload = list_payload(ctx.store, ctx.evaluate())
    lines = []
    for title in ("current", "frozen", "superseded"):
        lines.append(f"{title} ({len(payload[title])}):")
        for entry in payload[title]:
            lines.extend(_evidence_lines([entry], indent="  "))
            if "frozen_because" in entry:
                lines.append(f"      frozen because: {', '.join(entry['frozen_because'])}")
    return 0, payload, lines


def _named(args):
    by, reason = args.by.strip(), args.reason.strip()
    if not by:
        raise InputError("--by needs a name; anonymous unfreezing is not a feature")
    if not reason:
        raise InputError("--reason needs words; a decision without a reason cannot be audited")
    return by, reason


def command_resolve(ctx):
    by, reason = _named(ctx.args)
    winner = ctx.store.by_id(ctx.args.choose)
    if winner is None or not winner.active or winner.key != ctx.args.key:
        raise InputError(
            f"--choose {ctx.args.choose!r} is not an active memory for {ctx.args.key}"
        )
    ctx.check_chain()
    evaluation = ctx.evaluate()
    losers = {
        entry.id: entry
        for entry in ctx.store.active()
        if entry.key == ctx.args.key and entry.id != winner.id
    }
    # Choosing a memory also settles the contradiction pairs it stands in,
    # including pairs across keys; otherwise those could never be resolved.
    for finding in evaluation.findings:
        if finding["type"] in ("explicit_contradiction", "detector_contradiction") \
                and winner.id in finding["entry_ids"]:
            for entry_id in finding["entry_ids"]:
                if entry_id != winner.id:
                    losers[entry_id] = ctx.store.by_id(entry_id)
    if not losers:
        raise InputError(
            f"nothing to resolve: {winner.id} has no active rival for {ctx.args.key} "
            "and stands in no contradiction pair"
        )
    for entry in losers.values():
        entry.data["status"] = "superseded"
        entry.data["superseded_by"] = winner.id
    winner.data.setdefault("status", "active")
    ctx.store.save(set(losers) | {winner.id})
    after = check_payload(ctx.store, ctx.evaluate(), ctx.args.key)
    ctx.log(
        "resolve", after["decision"], key=ctx.args.key,
        entry_ids=[winner.id, *losers], by=by, reason=reason,
        details={"chosen": winner.id, "superseded": sorted(losers)},
    )
    payload = {
        "key": ctx.args.key, "chosen": winner.id, "superseded": sorted(losers),
        "by": by, "reason": reason, "decision": after["decision"],
        "now": format_time(ctx.now),
    }
    lines = [
        f"RESOLVED by {by}: {ctx.args.key} = {winner.data['value']!r} ({winner.id} stands)",
        f"  superseded, kept with pointers: {', '.join(sorted(losers))}",
        f"  reason: {reason}",
    ]
    if after["decision"] != "allowed":
        lines.append("  the key is still frozen:")
        lines.extend(_finding_lines(after["reasons"]))
        return 2, payload, lines
    return 0, payload, lines


def command_revalidate(ctx):
    by, reason = _named(ctx.args)
    entry = ctx.store.by_id(ctx.args.id)
    if entry is None:
        raise InputError(f"no memory with id {ctx.args.id!r}")
    if not entry.active:
        raise InputError(
            f"{entry.id} is superseded by {entry.data['superseded_by']}; "
            "superseded memories do not come back"
        )
    until = parse_time(ctx.args.valid_until, "--valid-until")
    if until <= ctx.now:
        raise InputError(
            f"--valid-until {ctx.args.valid_until} is not after now "
            f"({format_time(ctx.now)}); revalidation means a new lease on life, not a nod"
        )
    ctx.check_chain()
    ctx.evaluate()  # a failing detector blocks before anything is written
    previous = entry.data.get("valid_until")
    entry.data["valid_until"] = ctx.args.valid_until
    ctx.store.save({entry.id})
    after = check_payload(ctx.store, ctx.evaluate(), entry.key)
    ctx.log(
        "revalidate", after["decision"], key=entry.key, entry_ids=[entry.id],
        by=by, reason=reason,
        details={"previous_valid_until": previous, "valid_until": ctx.args.valid_until},
    )
    payload = {
        "id": entry.id, "key": entry.key, "valid_until": ctx.args.valid_until,
        "previous_valid_until": previous, "by": by, "reason": reason,
        "decision": after["decision"], "now": format_time(ctx.now),
    }
    lines = [
        f"REVALIDATED by {by}: {entry.key} ({entry.id}) is valid until {ctx.args.valid_until}",
        f"  reason: {reason}",
    ]
    if after["decision"] != "allowed":
        lines.append("  the key is still frozen:")
        lines.extend(_finding_lines(after["reasons"]))
        return 2, payload, lines
    return 0, payload, lines


def command_audit(ctx):
    rows, error = verify_audit(ctx.audit_path)
    payload = {
        "chain": "broken" if error else "ok",
        "error": error,
        "entries": rows,
    }
    lines = []
    for row in rows:
        line = (
            f"#{row['seq']} {row['at']} {row['action']} -> {row['decision']}"
        )
        if row.get("key"):
            line += f" [{row['key']}]"
        if row.get("by"):
            line += f" by {row['by']}"
        if row.get("reason"):
            line += f" -- {row['reason']}"
        lines.append(line)
        lines.append(f"    hash {row['hash'][:16]}  prev {row['prev_hash'][:16]}")
    if error:
        lines.append(f"CHAIN BROKEN at {error}")
        return 2, payload, lines
    lines.append(f"chain ok: {len(rows)} entr{'y' if len(rows) == 1 else 'ies'}, append-only, hashes recompute")
    return 0, payload, lines


COMMANDS = {
    "scan": command_scan,
    "check": command_check,
    "list": command_list,
    "resolve": command_resolve,
    "revalidate": command_revalidate,
    "audit": command_audit,
}


def _emit(args, payload, lines):
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        print("\n".join(lines))


def main(argv=None):
    args = build_parser().parse_args(argv)
    ctx = None
    try:
        ctx = Context(args)
        code, payload, lines = COMMANDS[args.command](ctx)
    except InputError as exc:
        _emit(args, {"decision": "error", "error": str(exc)}, [f"INPUT ERROR: {exc}"])
        return 3
    except BlockedError as exc:
        if ctx is not None and args.command in AUDITED:
            try:
                ctx.log(args.command, "blocked", key=getattr(args, "key", None),
                        details={"error": str(exc)})
            except BlockedError:
                pass  # the chain itself is broken; the block below says so
        _emit(args, {"decision": "blocked", "error": str(exc)}, [f"BLOCKED: {exc}"])
        return 2
    _emit(args, payload, lines)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
