"""Core of memory-conflict-gate: parsing, detection, decisions, audit.

Standard library only. No network, no keys, no model calls in the core
path. The one optional external process is a detector command the user
configures explicitly (SPEC K11); it is off unless --detector is given.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

FIELDS = (
    "id",
    "key",
    "value",
    "text",
    "source",
    "recorded_at",
    "valid_until",
    "status",
    "superseded_by",
    "contradicts",
)
REQUIRED = ("id", "key", "value", "source", "recorded_at")
GENESIS = "0" * 64


class InputError(Exception):
    """Malformed store or bad arguments. CLI exit 3."""


class BlockedError(Exception):
    """The gate cannot vouch for anything right now (detector failure,
    broken audit chain). CLI exit 2 -- never a pass."""


# ---------------------------------------------------------------- time

def parse_time(raw, where="timestamp"):
    if not isinstance(raw, str) or not raw.strip():
        raise InputError(f"{where}: expected an ISO 8601 timestamp string")
    text = raw.strip()
    candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        moment = datetime.fromisoformat(candidate)
    except ValueError:
        raise InputError(f"{where}: not an ISO 8601 timestamp: {raw!r}") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def format_time(moment):
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize(value):
    """The whole normalization, per SPEC K3: trim, then casefold.

    Anything else -- punctuation, wording, units -- makes two values
    different values. The gate does not guess that "yes" means "true".
    """
    return value.strip().casefold()


# ---------------------------------------------------------------- entries

@dataclass
class Entry:
    data: dict
    origin: str  # "memories.jsonl line 3" -- named in every error
    path: Path | None = None  # markdown file holding this entry, if any

    @property
    def id(self):
        return self.data["id"]

    @property
    def key(self):
        return self.data["key"]

    @property
    def status(self):
        return self.data.get("status", "active")

    @property
    def active(self):
        return self.status == "active"


def validate_entry(data, origin):
    if not isinstance(data, dict):
        raise InputError(f"{origin}: entry is not a JSON object")
    unknown = sorted(set(data) - set(FIELDS))
    if unknown:
        raise InputError(
            f"{origin}: unknown field(s) {', '.join(unknown)} "
            f"(known fields: {', '.join(FIELDS)})"
        )
    for name in REQUIRED:
        if name not in data:
            raise InputError(f"{origin}: missing required field {name!r}")
        if not isinstance(data[name], str) or not data[name].strip():
            raise InputError(f"{origin}: field {name!r} must be a non-empty string")
    for name in ("text", "valid_until", "superseded_by"):
        if name in data and not isinstance(data[name], str):
            raise InputError(f"{origin}: field {name!r} must be a string")
    parse_time(data["recorded_at"], f"{origin} recorded_at")
    if "valid_until" in data:
        parse_time(data["valid_until"], f"{origin} valid_until")
    status = data.get("status", "active")
    if status not in ("active", "superseded"):
        raise InputError(
            f"{origin}: status must be 'active' or 'superseded', got {status!r}"
        )
    if status == "superseded" and not str(data.get("superseded_by", "")).strip():
        raise InputError(
            f"{origin}: superseded entry {data['id']!r} needs a superseded_by pointer"
        )
    contradicts = data.get("contradicts", [])
    if not isinstance(contradicts, list) or not all(
        isinstance(item, str) and item.strip() for item in contradicts
    ):
        raise InputError(f"{origin}: contradicts must be a list of entry ids")
    if data["id"] in contradicts:
        raise InputError(f"{origin}: entry {data['id']!r} contradicts itself")
    return data


def evidence(entry):
    """The pointer bundle every report carries: who said it, when, from where."""
    out = {
        "id": entry.id,
        "key": entry.key,
        "value": entry.data["value"],
        "source": entry.data["source"],
        "recorded_at": entry.data["recorded_at"],
    }
    if "valid_until" in entry.data:
        out["valid_until"] = entry.data["valid_until"]
    if entry.status == "superseded":
        out["superseded_by"] = entry.data["superseded_by"]
    return out


# ---------------------------------------------------------------- store

@dataclass
class Store:
    path: Path
    kind: str  # "jsonl" or "markdown"
    entries: list = field(default_factory=list)
    # markdown bookkeeping: path -> {"lines": [...], "blocks": {id: (start, end)}}
    files: dict = field(default_factory=dict)

    def by_id(self, entry_id):
        for entry in self.entries:
            if entry.id == entry_id:
                return entry
        return None

    def active(self):
        return [entry for entry in self.entries if entry.active]

    def save(self, changed_ids):
        if self.kind == "jsonl":
            lines = [
                json.dumps(entry.data, sort_keys=True, ensure_ascii=False)
                for entry in self.entries
            ]
            _atomic_write(self.path, "\n".join(lines) + ("\n" if lines else ""))
            return
        touched = {
            entry.path for entry in self.entries if entry.id in changed_ids
        }
        for path in sorted(touched):
            record = self.files[path]
            lines, blocks = record["lines"], record["blocks"]
            out, index = [], 0
            starts = {span[0]: (entry_id, span[1]) for entry_id, span in blocks.items()}
            while index < len(lines):
                if index in starts:
                    entry_id, end = starts[index]
                    out.append(render_block(self.by_id(entry_id).data))
                    index = end + 1
                else:
                    out.append(lines[index])
                    index += 1
            _atomic_write(path, "".join(out))


def _atomic_write(path, text):
    handle, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def load_store(raw_path):
    path = Path(raw_path)
    if not path.exists():
        raise InputError(f"store path does not exist: {raw_path}")
    if path.is_dir():
        store = _load_markdown(path)
    elif path.suffix == ".jsonl":
        store = _load_jsonl(path)
    else:
        raise InputError(
            f"store must be a .jsonl file or a directory of markdown files: {raw_path}"
        )
    _check_references(store)
    return store


def _load_jsonl(path):
    store = Store(path=path, kind="jsonl")
    for number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not line.strip():
            continue
        origin = f"{path} line {number}"
        try:
            data = json.loads(line)
        except json.JSONDecodeError as exc:
            raise InputError(f"{origin}: invalid JSON ({exc.msg})") from None
        store.entries.append(Entry(validate_entry(data, origin), origin))
    return store


def render_block(data):
    lines = ["```memory"]
    for name in FIELDS:
        if name not in data:
            continue
        value = data[name]
        if name == "contradicts":
            if not value:
                continue
            value = ", ".join(value)
        lines.append(f"{name}: {value}")
    lines.append("```")
    return "\n".join(lines) + "\n"


def _load_markdown(path):
    store = Store(path=path, kind="markdown")
    for file_path in sorted(path.rglob("*.md")):
        if any(part.startswith(".") for part in file_path.relative_to(path).parts):
            continue
        lines = file_path.read_text(encoding="utf-8").splitlines(keepends=True)
        blocks = {}
        index = 0
        while index < len(lines):
            if lines[index].strip() != "```memory":
                index += 1
                continue
            start = index
            index += 1
            body = []
            while index < len(lines) and lines[index].strip() != "```":
                body.append((index + 1, lines[index].rstrip("\n")))
                index += 1
            if index >= len(lines):
                raise InputError(
                    f"{file_path} line {start + 1}: memory block is never closed"
                )
            origin = f"{file_path} line {start + 1}"
            data = {}
            for number, line in body:
                if not line.strip():
                    continue
                if ":" not in line:
                    raise InputError(
                        f"{file_path} line {number}: expected 'field: value', got {line!r}"
                    )
                name, _, value = line.partition(":")
                name, value = name.strip(), value.strip()
                if name in data:
                    raise InputError(f"{file_path} line {number}: duplicate field {name!r}")
                data[name] = (
                    [item.strip() for item in value.split(",") if item.strip()]
                    if name == "contradicts"
                    else value
                )
            entry = Entry(validate_entry(data, origin), origin, path=file_path)
            store.entries.append(entry)
            blocks[entry.id] = (start, index)
            index += 1
        store.files[file_path] = {"lines": lines, "blocks": blocks}
    return store


def _check_references(store):
    seen = {}
    for entry in store.entries:
        if entry.id in seen:
            raise InputError(
                f"{entry.origin}: duplicate id {entry.id!r} "
                f"(first seen at {seen[entry.id]})"
            )
        seen[entry.id] = entry.origin
    for entry in store.entries:
        for target in entry.data.get("contradicts", []):
            if target not in seen:
                raise InputError(
                    f"{entry.origin}: contradicts points at unknown id {target!r}"
                )
        pointer = entry.data.get("superseded_by")
        if entry.status == "superseded" and pointer not in seen:
            raise InputError(
                f"{entry.origin}: superseded_by points at unknown id {pointer!r}"
            )


# ---------------------------------------------------------------- detection

@dataclass
class Evaluation:
    findings: list
    now: datetime

    @property
    def frozen_keys(self):
        return sorted({key for finding in self.findings for key in finding["keys"]})

    def findings_for(self, key):
        return [finding for finding in self.findings if key in finding["keys"]]


def _finding(kind, entries, message, extra=None):
    ordered = sorted(entries, key=lambda entry: entry.id)
    finding = {
        "type": kind,
        "keys": sorted({entry.key for entry in ordered}),
        "entry_ids": [entry.id for entry in ordered],
        "entries": [evidence(entry) for entry in ordered],
        "message": message,
    }
    if extra:
        finding.update(extra)
    return finding


def evaluate(store, now, detector=None, detector_timeout=10.0):
    active = store.active()
    findings = []

    by_key = {}
    for entry in active:
        by_key.setdefault(entry.key, []).append(entry)
    for key in sorted(by_key):
        group = by_key[key]
        if len({normalize(entry.data["value"]) for entry in group}) > 1:
            values = ", ".join(
                f"{entry.id}={entry.data['value']!r}"
                for entry in sorted(group, key=lambda item: item.id)
            )
            findings.append(
                _finding(
                    "value_conflict",
                    group,
                    f"{key} has {len(group)} active memories that disagree: {values}",
                )
            )

    for entry in sorted(active, key=lambda item: item.id):
        raw = entry.data.get("valid_until")
        if raw and parse_time(raw) < now:
            findings.append(
                _finding(
                    "expired",
                    [entry],
                    f"{entry.key} ({entry.id}) expired at {raw}; "
                    "an expired rule is not a deleted rule",
                    {"valid_until": raw},
                )
            )

    pairs = set()
    for entry in active:
        for target_id in entry.data.get("contradicts", []):
            target = store.by_id(target_id)
            if target is not None and target.active:
                pairs.add(tuple(sorted((entry.id, target.id))))
    for first, second in sorted(pairs):
        a, b = store.by_id(first), store.by_id(second)
        findings.append(
            _finding(
                "explicit_contradiction",
                [a, b],
                f"{first} ({a.key}) and {second} ({b.key}) are marked as contradicting each other",
                {"source": "explicit"},
            )
        )

    if detector:
        for first, second, note in run_detector(detector, active, now, detector_timeout):
            a, b = store.by_id(first), store.by_id(second)
            message = (
                f"detector reports {first} ({a.key}) and {second} ({b.key}) contradict each other"
            )
            if note:
                message += f": {note}"
            findings.append(
                _finding("detector_contradiction", [a, b], message, {"source": "detector"})
            )

    findings.sort(key=lambda item: (item["type"], item["keys"], item["entry_ids"]))
    return Evaluation(findings=findings, now=now)


def run_detector(command, active, now, timeout):
    """Run the user's detector. Any failure blocks; it never passes quietly.

    Protocol (SPEC K11): the command reads one JSON object on stdin,
    {"now": ..., "entries": [active entries]}, and writes one JSON object
    on stdout, {"contradictions": [{"a": id, "b": id, "note": optional}]}.
    """
    argv = shlex.split(command)
    if not argv:
        raise BlockedError("detector command is empty")
    payload = json.dumps(
        {
            "now": format_time(now),
            "entries": [entry.data for entry in sorted(active, key=lambda item: item.id)],
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    try:
        result = subprocess.run(
            argv, input=payload, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        raise BlockedError(f"detector timed out after {timeout:g}s") from None
    except OSError as exc:
        raise BlockedError(f"detector could not be run: {exc}") from None
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[:200]
        raise BlockedError(
            f"detector exited {result.returncode}" + (f": {detail}" if detail else "")
        )
    try:
        answer = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise BlockedError("detector output is not JSON") from None
    if not isinstance(answer, dict) or not isinstance(answer.get("contradictions"), list):
        raise BlockedError('detector output must be {"contradictions": [...]}')
    known = {entry.id for entry in active}
    pairs = []
    seen = set()
    for item in answer["contradictions"]:
        if not isinstance(item, dict) or not {"a", "b"} <= set(item):
            raise BlockedError('each detector contradiction needs "a" and "b" entry ids')
        first, second = item["a"], item["b"]
        if first not in known or second not in known:
            raise BlockedError(
                f"detector named an id that is not an active memory: {first!r}, {second!r}"
            )
        if first == second:
            raise BlockedError(f"detector says {first!r} contradicts itself")
        pair = tuple(sorted((first, second)))
        if pair in seen:
            continue
        seen.add(pair)
        note = item.get("note")
        pairs.append((pair[0], pair[1], note if isinstance(note, str) else ""))
    return sorted(pairs)


# ---------------------------------------------------------------- payloads

def check_payload(store, evaluation, key):
    active = sorted(
        (entry for entry in store.active() if entry.key == key),
        key=lambda entry: entry.id,
    )
    base = {"key": key, "now": format_time(evaluation.now)}
    if not active:
        return {
            **base,
            "decision": "blocked",
            "reasons": [
                {
                    "type": "missing",
                    "keys": [key],
                    "entry_ids": [],
                    "entries": [],
                    "message": (
                        f"no active memory for {key}; missing is not the same "
                        "as 'no rule, go ahead'"
                    ),
                }
            ],
        }
    reasons = evaluation.findings_for(key)
    if reasons:
        return {**base, "decision": "blocked", "reasons": reasons}
    return {
        **base,
        "decision": "allowed",
        "value": active[0].data["value"].strip(),
        "entries": [evidence(entry) for entry in active],
    }


def scan_payload(store, evaluation):
    return {
        "now": format_time(evaluation.now),
        "decision": "blocked" if evaluation.findings else "clean",
        "frozen_keys": evaluation.frozen_keys,
        "findings": evaluation.findings,
        "counts": {
            "entries": len(store.entries),
            "active": len(store.active()),
            "superseded": len(store.entries) - len(store.active()),
            "frozen_keys": len(evaluation.frozen_keys),
        },
    }


def list_payload(store, evaluation):
    frozen = set(evaluation.frozen_keys)
    buckets = {"current": [], "frozen": [], "superseded": []}
    for entry in sorted(store.entries, key=lambda item: (item.key, item.id)):
        if not entry.active:
            buckets["superseded"].append(evidence(entry))
        elif entry.key in frozen:
            row = evidence(entry)
            row["frozen_because"] = sorted(
                {finding["type"] for finding in evaluation.findings_for(entry.key)}
            )
            buckets["frozen"].append(row)
        else:
            buckets["current"].append(evidence(entry))
    return {"now": format_time(evaluation.now), **buckets}


# ---------------------------------------------------------------- audit

def audit_path_for(store, override=None):
    if override:
        return Path(override)
    base = store.path if store.kind == "markdown" else store.path.parent
    return base / "audit.jsonl"


def _row_hash(row):
    payload = {name: value for name, value in row.items() if name != "hash"}
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256((row["prev_hash"] + canonical).encode("utf-8")).hexdigest()


def verify_audit(path):
    """Return (rows, error). Error names the line; rows stop before it."""
    if not path.exists():
        return [], None
    rows, previous = [], GENESIS
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    for number, line in enumerate(lines, start=1):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            return rows, f"line {number}: not JSON"
        if not isinstance(row, dict) or "hash" not in row or "prev_hash" not in row:
            return rows, f"line {number}: missing hash fields"
        if row.get("seq") != number:
            return rows, f"line {number}: seq is {row.get('seq')!r}, expected {number}"
        if row["prev_hash"] != previous:
            return rows, f"line {number}: prev_hash does not match the line before it"
        if _row_hash(row) != row["hash"]:
            return rows, f"line {number}: hash does not match the contents (edited after the fact?)"
        rows.append(row)
        previous = row["hash"]
    return rows, None


def append_audit(path, *, at, action, decision, key=None, entry_ids=(),
                 by=None, reason=None, details=None):
    rows, error = verify_audit(path)
    if error:
        raise BlockedError(f"audit chain is broken at {error}; refusing to append")
    row = {
        "seq": len(rows) + 1,
        "at": format_time(at),
        "action": action,
        "key": key,
        "entry_ids": sorted(entry_ids),
        "decision": decision,
        "by": by,
        "reason": reason,
        "details": details or {},
        "prev_hash": rows[-1]["hash"] if rows else GENESIS,
    }
    row["hash"] = _row_hash(row)
    with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")
    return row
