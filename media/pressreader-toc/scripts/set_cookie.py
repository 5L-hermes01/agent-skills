#!/usr/bin/env python3
"""Update PR_COOKIE in .env from a pasted ft.pressreader.com Cookie header.

Never prints the cookie value back out (except --dry-run), so it's safe to
pipe from clipboard without leaking the secret into a shared terminal/log.

Usage:
    pbpaste | python3 scripts/set_cookie.py       # macOS clipboard
    python3 scripts/set_cookie.py path/to/cookie.txt
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path


def parse(raw: str) -> dict[str, str]:
    raw = raw.strip()
    cookies: dict[str, str] = {}
    lines = []
    for line in raw.splitlines():
        line = re.sub(r"^\s*(set-)?cookie\s*:\s*", "", line, flags=re.IGNORECASE)
        if line.strip():
            lines.append(line)
    joined = "; ".join(lines) if len(lines) > 1 else raw
    joined = re.sub(r"^\s*(set-)?cookie\s*:\s*", "", joined, flags=re.IGNORECASE)
    for part in joined.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if name.lower() in {"path", "domain", "expires", "max-age", "samesite", "secure", "httponly"}:
            continue
        if name and value:
            cookies[name] = value
    return cookies


def update_env(env_path: Path, blob: str, dry_run: bool = False) -> str:
    existing = env_path.read_text() if env_path.exists() else ""
    lines = existing.splitlines() if existing else []
    out_lines: list[str] = []
    seen = False
    for line in lines:
        if re.match(r"\s*PR_COOKIE\s*=", line):
            out_lines.append(f"PR_COOKIE={blob}")
            seen = True
        else:
            out_lines.append(line)
    if not seen:
        out_lines.append(f"PR_COOKIE={blob}")
    body = "\n".join(out_lines).rstrip() + "\n"
    if dry_run:
        return body
    # Create/open with 0600 so the cookie is never readable group/world
    # between creation and the chmod.
    fd = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as env_file:
        env_file.write(body)
    return body


def main() -> int:
    args = [a for a in sys.argv[1:] if a != "--dry-run"]
    dry_run = "--dry-run" in sys.argv[1:]

    if args:
        raw = Path(args[0]).read_text()
    elif not sys.stdin.isatty():
        raw = sys.stdin.read()
    else:
        print("Paste the ft.pressreader.com Cookie header, then Ctrl-D:", file=sys.stderr)
        raw = sys.stdin.read()

    cookies = parse(raw)
    if not cookies:
        print("ERROR: no cookies parsed from input.", file=sys.stderr)
        return 1

    blob = "; ".join(f"{k}={v}" for k, v in cookies.items())
    env_path = Path(__file__).resolve().parent.parent / ".env"
    body = update_env(env_path, blob, dry_run=dry_run)

    print(f"Parsed {len(cookies)} cookies.", file=sys.stderr)
    if dry_run:
        print("(dry-run; not writing)", file=sys.stderr)
        print(body)
    else:
        print(f"Wrote {env_path} (mode 600).", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
