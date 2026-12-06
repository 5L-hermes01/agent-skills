#!/usr/bin/env python3
"""jargon-weekly-notify: deterministic weekly jargon digest (no_agent cron).

Posts the week's NEW jargon terms (first_seen within the last 7 days) to the
Signal "Weekly Updates" group, with meanings at all three complexity levels and
a per-source frequency breakdown from the registry's seen_in history.

Signal-friendly by construction: terms are ranked by how often they were actually
seen, the post is capped at DEFAULT_MAX_TERMS (the rest stay in the registry and
are named in one trailing line), and anything still over SIGNAL_CHUNK is split
into numbered messages so Signal never truncates it.

Usage: jargon_weekly_notify.py [--dry-run] [--self-test] [--max-terms N]
                               [--def-chars N] [--force] [--target SIGNAL_TARGET]

Silent (empty stdout) when there are no new terms for the week. State kept in
/opt/data/references/jargon-weekly-posted.json keyed by ISO year-week so a
week is posted exactly once.

Usage: jargon_weekly_notify.py [--dry-run] [--self-test]
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone, timedelta

REGISTRY_PATHS = [
    "/opt/data/references/jargon-registry.json",
    "/opt/data/skills/research/jargon/references/jargon-registry.json",
    "/opt/data/repos/agent-skills/research/jargon/references/jargon-registry.json",
]
STATE_PATH = "/opt/data/references/jargon-weekly-posted.json"
SIGNAL_TARGET = "signal:Weekly AI Updates"
WINDOW_DAYS = 7

LEVEL_LABELS = {"kindergarten": "ELI5", "high-school": "School", "doctor": "PhD"}
SOURCE_LABELS = {
    "arxiv": "arXiv",
    "ai-news": "AI-news",
    "xdigest": "X digest",
    "x": "X",
    "hn-brief": "HN",
    "hn": "HN",
    "waytoagi": "WaytoAGI",
    "smol-ai": "AI-news",
}

# Signal-friendly delivery. A week can hold 90+ terms (~12 KB), which arrives as a
# wall of text or gets truncated, so the post is ranked by how often each term
# actually appeared and capped; anything left out is named in one line and stays
# queryable in the registry.
SIGNAL_CHUNK = 1600        # per-message budget, same as the HN brief's Signal path
DEFAULT_MAX_TERMS = 6      # ~2 messages; the rest stay queryable in the registry
DEFAULT_DEF_CHARS = 140    # the registry keeps the full definition, the post clips


def atomic_write(path, data):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def load_json(paths, required, what):
    for p in paths:
        if os.path.exists(p):
            with open(p) as f:
                return json.load(f)
    if required:
        print(f"ERROR: {what} not found at any of {paths}", file=sys.stderr)
        raise SystemExit(1)
    return None


def week_key():
    d = datetime.now(timezone.utc)
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def source_count(seen_in):
    """Count seen_in entries per source bucket."""
    counts = {}
    for entry in seen_in or []:
        src = entry.split(":", 1)[0]
        counts[src] = counts.get(src, 0) + 1
    return counts


def term_frequency(entry):
    """How often the term was actually seen across all sources, this week included."""
    return sum(source_count(entry.get("seen_in")).values())


def select_terms(terms, registry, limit):
    """Rank by real-world frequency, newest first on ties, then apply the cap.

    Returns (chosen, omitted). The ranking is a delivery decision only — the
    registry keeps every term, so dropping the tail from the post loses nothing.
    """
    ranked = sorted(
        terms,
        key=lambda t: (term_frequency(registry.get(t, {})),
                       registry.get(t, {}).get("first_seen", ""),
                       t.lower()),
        reverse=True,
    )
    if limit and limit > 0:
        return ranked[:limit], ranked[limit:]
    return ranked, []


def split_text(text, limit=SIGNAL_CHUNK):
    """Split on line boundaries into messages that fit the Signal budget."""
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                parts.append(cur.rstrip())
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        if not cur:
            cur = line
        elif len(cur) + 1 + len(line) > limit:
            parts.append(cur.rstrip())
            cur = line
        else:
            cur += "\n" + line
    if cur.strip():
        parts.append(cur.rstrip())
    return parts


def build_message(terms, registry, omitted=0, def_chars=DEFAULT_DEF_CHARS):
    lines = [
        "Weekly AI updates — new jargon seen across this week's feeds:",
        "",
    ]
    for t in terms:
        entry = registry.get(t, {})
        pp = entry.get("plainspeak") or {}
        src_lvl = entry.get("source_level", "doctor")
        lines.append(f"• {t} (from {src_lvl}-level sources)")
        for lv in ("kindergarten", "high-school", "doctor"):
            d = pp.get(lv)
            if d:
                d = re.sub(r"\s+", " ", d).strip()
                if len(d) > def_chars:
                    d = d[:def_chars - 3].rstrip(" ,;:—-") + "..."
                lines.append(f"  {LEVEL_LABELS[lv]}: {d}")
        c = source_count(entry.get("seen_in"))
        if c:
            parts = ", ".join(
                f"{SOURCE_LABELS.get(s, s)} ×{n}" for s, n in sorted(c.items()))
            lines.append(f"  seen in: {parts}")
        first = entry.get("first_seen", "?")
        lines.append(f"  first seen: {first}")
        lines.append("")
    if omitted:
        lines.append(f"…and {omitted} more new term(s) this week — in the registry if you want them.")
    return "\n".join(lines).rstrip()


def send_signal(text, dry, target=SIGNAL_TARGET):
    if dry:
        parts = split_text(text)
        print(f"[dry-run] {len(text)} chars, {len(parts)} message(s) to {target}:\n")
        print(text)
        return True
    parts = split_text(text)
    n = len(parts)
    for i, part in enumerate(parts, 1):
        body = part if n == 1 else f"[{i}/{n}]\n{part}"
        cmd = ["hermes", "send", "--to", target, "--", body]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            print(f"ERROR: hermes send failed rc={r.returncode} on chunk {i}/{n}: "
                  f"{r.stderr[:300]}", file=sys.stderr)
            return False
        if n > 1:
            time.sleep(1.0)
    return True


def main():
    dry = "--dry-run" in sys.argv
    self_test = "--self-test" in sys.argv
    max_terms = int(os.environ.get("JARGON_MAX_TERMS", DEFAULT_MAX_TERMS))
    def_chars = int(os.environ.get("JARGON_DEF_CHARS", DEFAULT_DEF_CHARS))
    for i, a in enumerate(sys.argv):
        if a == "--max-terms" and i + 1 < len(sys.argv):
            max_terms = int(sys.argv[i + 1])
        elif a.startswith("--max-terms="):
            max_terms = int(a.split("=", 1)[1])
        elif a == "--def-chars" and i + 1 < len(sys.argv):
            def_chars = int(sys.argv[i + 1])
        elif a.startswith("--def-chars="):
            def_chars = int(a.split("=", 1)[1])
    force = "--force" in sys.argv
    target = SIGNAL_TARGET
    for i, a in enumerate(sys.argv):
        if a == "--target" and i + 1 < len(sys.argv):
            target = sys.argv[i + 1]
        elif a.startswith("--target="):
            target = a.split("=", 1)[1]

    registry = load_json(REGISTRY_PATHS, True, "jargon registry")
    terms = registry.get("terms", {})

    state = {}
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH) as f:
                state = json.load(f)
        except Exception:
            state = {}
    posted_weeks = set(state.get("posted_weeks", []))

    wk = week_key()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)) \
        .strftime("%Y-%m-%d")

    new_terms = []
    if wk in posted_weeks and not dry and not self_test and not force:
        # Already posted for this ISO week: stay silent, so a re-run (manual
        # trigger, catch-up, retry) can never double-post the same week. A
        # --dry-run still renders, so the post can be inspected any time.
        sys.exit(0)
    if force and wk in posted_weeks:
        print(f"FORCED: {wk} is already marked posted; sending anyway to {target}",
              file=sys.stderr)
    for t, e in sorted(terms.items(), key=lambda kv: kv[1].get("first_seen", "")):
        fs = e.get("first_seen", "")
        if fs >= cutoff:
            new_terms.append((t, e))

    if self_test:
        # Synthesize: pretend the 3 newest registry terms are new this week
        newest = sorted(terms.items(), key=lambda kv: kv[1].get("first_seen", ""))[-3:]
        fake = dict(newest)
        text = build_message(fake, terms)
        assert "• " in text and "ELI5" in text and "seen in" in text
        chosen, omitted = select_terms(list(fake), terms, 2)
        assert len(chosen) == 2 and len(omitted) == 1, "cap should keep 2 and omit 1"
        assert build_message(chosen, terms, omitted=1).count("• ") == 2
        assert 1 <= len(split_text(text)) <= 3, "3 terms should fit a few chunks"
        print("[self-test] render OK:\n" + text)
        print("[self-test] cap OK: 2 chosen, 1 omitted")
        print("[self-test] PASS")
        sys.exit(0)

    if not new_terms:
        # silent
        sys.exit(0)

    chosen, omitted = select_terms([t for t, _ in new_terms], terms, max_terms)
    text = build_message(chosen, terms, omitted=len(omitted), def_chars=def_chars)
    if not send_signal(text, dry, target):
        sys.exit(1)

    if not dry:
        posted_weeks.add(wk)
        atomic_write(STATE_PATH, {"posted_weeks": sorted(posted_weeks)})

    tail = (f" (top {max_terms} by frequency; {len(omitted)} more kept in the registry)"
            if omitted else "")
    print(f"jargon-weekly-notify: posted {len(chosen)} of {len(new_terms)} new term(s) "
          f"for {wk}{tail}")


if __name__ == "__main__":
    main()
