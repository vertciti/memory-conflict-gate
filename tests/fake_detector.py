"""A detector that does exactly what the test tells it to. No network.

It also documents the slot's protocol by example: entries arrive as one
JSON object on stdin, contradiction pairs leave as one JSON object on
stdout. A real detector would read the free text and judge it; this one
takes orders from argv so the tests stay deterministic.

    fake_detector.py pair <id> <id> [note]   report one contradiction
    fake_detector.py none                    report no contradictions
    fake_detector.py crash                   exit 1
    fake_detector.py garbage                 print something that is not JSON
    fake_detector.py sleep <seconds>         hang, to be timed out
"""

import json
import sys
import time

payload = json.load(sys.stdin)
assert "entries" in payload and "now" in payload
mode = sys.argv[1]

if mode == "pair":
    note = sys.argv[4] if len(sys.argv) > 4 else ""
    print(json.dumps({"contradictions": [
        {"a": sys.argv[2], "b": sys.argv[3], "note": note}
    ]}))
elif mode == "none":
    print(json.dumps({"contradictions": []}))
elif mode == "crash":
    print("detector fell over", file=sys.stderr)
    raise SystemExit(1)
elif mode == "garbage":
    print("these two probably disagree, honestly")
elif mode == "sleep":
    time.sleep(float(sys.argv[2]))
    print(json.dumps({"contradictions": []}))
else:
    raise SystemExit(f"unknown mode {mode!r}")
