#!/usr/bin/env python3
"""The pull-later queue — links parked for a real read, not a graveyard.

    reading-queue.py list [--status pending|done|all]
    reading-queue.py next                 # oldest pending item, url + title
    reading-queue.py add URL [--title T] [--kind K] [--notes N]
    reading-queue.py done ID [--note TEXT]
    reading-queue.py show ID

Queue file: /opt/data/references/reading-queue.json (durable — the nightly sync
only rewrites skills/). Writes are atomic (tmp + rename) so a dropped connection
can never truncate the queue.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date

QUEUE = "/opt/data/references/reading-queue.json"


def load() -> dict:
    if not os.path.exists(QUEUE):
        return {"version": 1, "queue": []}
    with open(QUEUE, encoding="utf-8") as fh:
        return json.load(fh)


def save(data: dict) -> None:
    tmp = QUEUE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, QUEUE)


def fmt(item: dict) -> str:
    mark = "✓" if item.get("status") == "done" else "·"
    url = item.get("url") or "(no url — needs one)"
    out = f"{mark} [{item['id']}] {item.get('title') or url}\n     {url}"
    if item.get("notes"):
        out += f"\n     note: {item['notes']}"
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="pull-later reading queue")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_list = sub.add_parser("list")
    p_list.add_argument("--status", default="pending", choices=["pending", "done", "all"])
    sub.add_parser("next")
    p_add = sub.add_parser("add")
    p_add.add_argument("url")
    p_add.add_argument("--title", default="")
    p_add.add_argument("--kind", default="link")
    p_add.add_argument("--notes", default="")
    p_done = sub.add_parser("done")
    p_done.add_argument("id", type=int)
    p_done.add_argument("--note", default="")
    p_show = sub.add_parser("show")
    p_show.add_argument("id", type=int)
    args = ap.parse_args()

    data = load()
    items = data["queue"]

    if args.cmd == "list":
        want = args.status
        rows = [i for i in items if want == "all" or i.get("status", "pending") == want]
        if not rows:
            print(f"queue is empty ({want})")
            return 0
        for i in rows:
            print(fmt(i))
        print(f"\n{len(rows)} {want} of {len(items)} item(s) · {QUEUE}")
        return 0

    if args.cmd == "next":
        pending = [i for i in items if i.get("status", "pending") == "pending"]
        if not pending:
            print("nothing pending")
            return 0
        print(fmt(pending[0]))
        return 0

    if args.cmd == "show":
        item = next((i for i in items if i["id"] == args.id), None)
        if not item:
            print(f"no item {args.id}", file=sys.stderr)
            return 1
        print(json.dumps(item, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "add":
        if any(i.get("url") == args.url for i in items):
            print(f"already queued: {args.url}")
            return 0
        new_id = max((i["id"] for i in items), default=0) + 1
        items.append({
            "id": new_id,
            "added": date.today().isoformat(),
            "url": args.url,
            "title": args.title or args.url,
            "kind": args.kind,
            "status": "pending",
            "notes": args.notes,
        })
        save(data)
        print(f"added [{new_id}] {args.title or args.url}")
        return 0

    if args.cmd == "done":
        item = next((i for i in items if i["id"] == args.id), None)
        if not item:
            print(f"no item {args.id}", file=sys.stderr)
            return 1
        item["status"] = "done"
        item["done_on"] = date.today().isoformat()
        if args.note:
            item["notes"] = (item.get("notes") or "") + ("\n" if item.get("notes") else "") + args.note
        save(data)
        print(f"done [{args.id}] {item.get('title') or item.get('url')}")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
