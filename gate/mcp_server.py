"""Read-only MCP server over stdio, written against the wire protocol.

No SDK: newline-delimited JSON-RPC 2.0, the initialize / tools/list /
tools/call surface, standard library only.

The point of this file is what is not in it. An agent can ask whether a
fact is usable, what is frozen, and what the store holds. There is no
resolve tool and no revalidate tool, and no tool writes anything -- not
the store, not the audit log. The agent can read the gate. It cannot
open it. Unfreezing lives in the CLI, in a named human's hands (SPEC K12).

Run it the way an MCP client would:

    python3 -m gate.mcp_server --store memories.jsonl
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone

from . import __version__
from .cli import GateArgumentParser
from .core import (
    BlockedError,
    InputError,
    check_payload,
    evaluate,
    list_payload,
    load_store,
    parse_time,
    scan_payload,
)

# Revisions this server has been exercised against. If the client asks
# for one of these it gets that one back; anything else gets the newest
# revision here, per the protocol's negotiation rule.
SUPPORTED = ("2025-06-18", "2025-03-26", "2024-11-05")
LATEST = SUPPORTED[0]

TOOLS = [
    {
        "name": "check_memory",
        "description": (
            "May this fact be used right now? Returns a structured decision: "
            "'allowed' with the value and its sources, or 'blocked' with the "
            "conflicts, expiry or absence that froze it. Blocked means stop "
            "and get a named human to resolve it in the CLI; there is no tool "
            "here that unfreezes anything."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "fact key, e.g. deploy.require_approval"}
            },
            "required": ["key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_conflicts",
        "description": (
            "Every frozen key in the store and why: value conflicts with both "
            "sides' sources, expired facts, explicit contradiction marks."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "list_memories",
        "description": (
            "The store in full, split into current, frozen and superseded. "
            "Superseded memories keep their pointers and are never usable."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "state": {
                    "type": "string",
                    "enum": ["current", "frozen", "superseded"],
                    "description": "optional: return only this bucket",
                }
            },
            "additionalProperties": False,
        },
    },
]


class Server:
    def __init__(self, store_path, now=None, detector=None, detector_timeout=10.0):
        self.store_path = store_path
        self.fixed_now = now
        self.detector = detector
        self.detector_timeout = detector_timeout

    def _fresh(self):
        # Re-read the store on every call. A gate answering from a cache
        # would be the exact failure this project exists to prevent.
        store = load_store(self.store_path)
        now = self.fixed_now or datetime.now(timezone.utc)
        return store, evaluate(store, now, self.detector, self.detector_timeout)

    def call_tool(self, name, arguments):
        if name not in {tool["name"] for tool in TOOLS}:
            raise KeyError(name)
        try:
            store, evaluation = self._fresh()
        except BlockedError as exc:
            # A failed detector is a block, not an error to shrug at.
            return {"decision": "blocked", "error": str(exc)}, False
        except InputError as exc:
            return {"decision": "error", "error": str(exc)}, True
        if name == "check_memory":
            key = arguments.get("key")
            if not isinstance(key, str) or not key.strip():
                return {"decision": "error", "error": "check_memory needs a key"}, True
            return check_payload(store, evaluation, key), False
        if name == "list_conflicts":
            return scan_payload(store, evaluation), False
        payload = list_payload(store, evaluation)
        state = arguments.get("state")
        if state in ("current", "frozen", "superseded"):
            payload = {"now": payload["now"], state: payload[state]}
        return payload, False

    def handle(self, message):
        method = message.get("method", "")
        params = message.get("params") or {}
        if "id" not in message:
            return None  # a notification; notifications get no reply
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        if method == "initialize":
            asked = params.get("protocolVersion")
            reply["result"] = {
                "protocolVersion": asked if asked in SUPPORTED else LATEST,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "memory-conflict-gate", "version": __version__},
                "instructions": (
                    "Read-only memory gate. Check a fact before acting on it; "
                    "a blocked decision means a named human must resolve it "
                    "outside this server."
                ),
            }
        elif method == "ping":
            reply["result"] = {}
        elif method == "tools/list":
            reply["result"] = {"tools": TOOLS}
        elif method == "tools/call":
            try:
                payload, is_error = self.call_tool(
                    params.get("name", ""), params.get("arguments") or {}
                )
            except KeyError:
                reply["error"] = {
                    "code": -32602,
                    "message": f"unknown tool: {params.get('name')!r}",
                }
                return reply
            reply["result"] = {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False),
                    }
                ],
                "structuredContent": payload,
                "isError": is_error,
            }
        else:
            reply["error"] = {"code": -32601, "message": f"method not found: {method}"}
        return reply

    def serve(self, stream_in=None, stream_out=None):
        stream_in = stream_in or sys.stdin
        stream_out = stream_out or sys.stdout
        for line in stream_in:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                response = {
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": "parse error"},
                }
            else:
                response = self.handle(message)
            if response is not None:
                stream_out.write(json.dumps(response, ensure_ascii=False) + "\n")
                stream_out.flush()


def main(argv=None):
    parser = GateArgumentParser(
        prog="python3 -m gate.mcp_server",
        description="Read-only MCP server for memory-conflict-gate (stdio).",
    )
    parser.add_argument("--store", required=True)
    parser.add_argument("--now", help="pin the instant judged against (testing)")
    parser.add_argument("--detector", help="optional detector command, as in the CLI")
    parser.add_argument("--detector-timeout", type=float, default=10.0)
    args = parser.parse_args(argv)
    try:
        now = parse_time(args.now, "--now") if args.now else None
        load_store(args.store)  # fail at startup, not on the agent's first call
    except InputError as exc:
        print(f"INPUT ERROR: {exc}", file=sys.stderr)
        return 3
    Server(args.store, now, args.detector, args.detector_timeout).serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
