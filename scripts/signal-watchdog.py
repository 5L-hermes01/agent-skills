#!/usr/bin/env python3
"""Signal health watchdog.

Why this exists: on 2026-12-06 signal-cli at host:32000 was unreachable for
11.5 minutes and the gateway's Signal adapter has no outbox — every reply
composed in that window was dropped with only a DEBUG-level "disconnected"
line. Discord queues; Signal does not. So the failure mode is silence, and
silence has to be made visible from outside the gateway.

Probes the JSON-RPC endpoint, tracks consecutive failures, and posts to
Discord (which queues) on the down and up transitions. Exit 0 and print
nothing while healthy, so it is quiet enough to run every 2 minutes.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

RPC = os.environ.get("SIGNAL_RPC_URL", "http://host.containers.internal:32000/api/v1/rpc")
DISCORD = os.environ.get("SIGNAL_WATCHDOG_TARGET", "discord:1389128531015110670")
STATE = "/opt/data/state/signal-watchdog.json"
OUTAGES = "/opt/data/state/signal-outages.jsonl"
FAILS_TO_ALERT = int(os.environ.get("SIGNAL_WATCHDOG_FAILS", "2"))


def probe(timeout=6.0) -> tuple[bool, str]:
    """True if the daemon answers at all. A 4xx still means alive."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "version", "params": {}}).encode()
    req = urllib.request.Request(RPC, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return True, f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return True, f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001 — connection refused/timeout/DNS all mean down
        return False, f"{type(e).__name__}: {e}"


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def save(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def notify(text, dry):
    if dry:
        print(f"[dry-run] would post to {DISCORD}: {text}")
        return
    cmd = ["hermes", "send", "-t", DISCORD, "--", text]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if r.returncode != 0:
        print(f"watchdog: alert send failed rc={r.returncode}: {r.stderr[:200]}", file=sys.stderr)


def main():
    dry = "--dry-run" in sys.argv
    healthy, detail = probe()
    st = load(STATE, {"consecutive_failures": 0, "down_since": None, "alerted": False})
    now = datetime.now(timezone.utc)

    if healthy:
        if st.get("alerted") and st.get("down_since"):
            try:
                since = datetime.fromisoformat(st["down_since"])
                mins = (now - since).total_seconds() / 60
            except ValueError:
                mins = 0.0
            notify(f"Signal back: signal-cli reachable again after ~{mins:.0f} min down. "
                   f"Anything sent during the gap was dropped — the gateway has no outbox.",
                   dry)
            with open(OUTAGES, "a") as f:
                f.write(json.dumps({"down": st["down_since"], "up": now.isoformat(),
                                    "minutes": round(mins, 1)}) + "\n")
        save(STATE, {"consecutive_failures": 0, "down_since": None, "alerted": False})
        return 0

    fails = int(st.get("consecutive_failures", 0)) + 1
    down_since = st.get("down_since") or now.isoformat()
    alerted = bool(st.get("alerted"))
    if fails >= FAILS_TO_ALERT and not alerted:
        notify(f"Signal is DOWN: signal-cli at {RPC} not answering ({detail}). "
               f"Down since {down_since} UTC (~{fails * 2} min). Replies to Signal are being "
               f"silently dropped until it returns — use Discord.", dry)
        alerted = True
    save(STATE, {"consecutive_failures": fails, "down_since": down_since, "alerted": alerted,
                 "last_detail": detail})
    print(f"signal-watchdog: DOWN ({fails}/{FAILS_TO_ALERT}) {detail}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
